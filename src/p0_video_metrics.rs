use std::{
    collections::{BTreeMap, BTreeSet},
    sync::{
        atomic::{AtomicU64, Ordering},
        Mutex, OnceLock,
    },
    time::{Duration, Instant},
};

static VIDEO_PACKETS: AtomicU64 = AtomicU64::new(0);
static WORKERS_STARTED: AtomicU64 = AtomicU64::new(0);
static WORKERS_ACTIVE: AtomicU64 = AtomicU64::new(0);
static DECODED_BATCHES: AtomicU64 = AtomicU64::new(0);
static TEXTURE_UPLOADS: AtomicU64 = AtomicU64::new(0);
static RGBA_NOTIFICATIONS: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct StreamKey {
    peer_id: String,
    remote_display: usize,
}

#[derive(Default)]
struct StreamMetrics {
    packets: u64,
    decoded_batches: u64,
    texture_uploads_accepted: u64,
    rgba_notifications_attempted: u64,
    consumers: BTreeSet<String>,
    last_decoded_at: Option<Instant>,
}

#[derive(Debug)]
pub struct StreamSnapshot {
    pub peer_id: String,
    pub remote_display: usize,
    pub packets: u64,
    pub decoded_batches: u64,
    pub texture_uploads_accepted: u64,
    pub rgba_notifications_attempted: u64,
    pub consumers: usize,
    pub last_frame_age_ms: Option<u64>,
}

#[derive(Default)]
pub struct StreamMetricsRegistry {
    streams: BTreeMap<StreamKey, StreamMetrics>,
}

impl StreamMetricsRegistry {
    fn stream(&mut self, peer_id: &str, remote_display: usize) -> &mut StreamMetrics {
        self.streams
            .entry(StreamKey {
                peer_id: peer_id.to_owned(),
                remote_display,
            })
            .or_default()
    }

    pub fn record_packet(&mut self, peer_id: &str, remote_display: usize) {
        self.stream(peer_id, remote_display).packets += 1;
    }

    pub fn record_decoded(&mut self, peer_id: &str, remote_display: usize, now: Instant) {
        let stream = self.stream(peer_id, remote_display);
        stream.decoded_batches += 1;
        stream.last_decoded_at = Some(now);
    }

    pub fn record_texture_upload(
        &mut self,
        peer_id: &str,
        remote_display: usize,
        consumer_id: &str,
    ) {
        let stream = self.stream(peer_id, remote_display);
        stream.texture_uploads_accepted += 1;
        if !consumer_id.is_empty() {
            stream.consumers.insert(consumer_id.to_owned());
        }
    }

    pub fn record_rgba_notification(
        &mut self,
        peer_id: &str,
        remote_display: usize,
        consumer_id: &str,
    ) {
        let stream = self.stream(peer_id, remote_display);
        stream.rgba_notifications_attempted += 1;
        if !consumer_id.is_empty() {
            stream.consumers.insert(consumer_id.to_owned());
        }
    }

    pub fn remove_consumer(&mut self, peer_id: &str, consumer_id: &str) {
        for (key, stream) in &mut self.streams {
            if key.peer_id == peer_id {
                stream.consumers.remove(consumer_id);
            }
        }
    }

    pub fn snapshots_at(&self, now: Instant) -> Vec<StreamSnapshot> {
        self.streams
            .iter()
            .map(|(key, stream)| StreamSnapshot {
                peer_id: key.peer_id.clone(),
                remote_display: key.remote_display,
                packets: stream.packets,
                decoded_batches: stream.decoded_batches,
                texture_uploads_accepted: stream.texture_uploads_accepted,
                rgba_notifications_attempted: stream.rgba_notifications_attempted,
                consumers: stream.consumers.len(),
                last_frame_age_ms: stream.last_decoded_at.map(|at| {
                    now.saturating_duration_since(at)
                        .as_millis()
                        .min(u64::MAX as u128) as u64
                }),
            })
            .collect()
    }
}

fn registry() -> &'static Mutex<StreamMetricsRegistry> {
    static REGISTRY: OnceLock<Mutex<StreamMetricsRegistry>> = OnceLock::new();
    REGISTRY.get_or_init(|| Mutex::new(StreamMetricsRegistry::default()))
}

pub fn stream_snapshots() -> Vec<StreamSnapshot> {
    registry()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .snapshots_at(Instant::now())
}

pub fn video_packet_for(peer_id: &str, remote_display: usize) {
    VIDEO_PACKETS.fetch_add(1, Ordering::Relaxed);
    registry()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .record_packet(peer_id, remote_display);
    report();
}

pub fn decoded_batch_for(peer_id: &str, remote_display: usize) {
    DECODED_BATCHES.fetch_add(1, Ordering::Relaxed);
    registry()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .record_decoded(peer_id, remote_display, Instant::now());
    report();
}

pub fn texture_upload_for(peer_id: &str, remote_display: usize, consumer_id: &str) {
    TEXTURE_UPLOADS.fetch_add(1, Ordering::Relaxed);
    registry()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .record_texture_upload(peer_id, remote_display, consumer_id);
    report();
}

pub fn rgba_notification_for(peer_id: &str, remote_display: usize, consumer_id: &str) {
    RGBA_NOTIFICATIONS.fetch_add(1, Ordering::Relaxed);
    registry()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .record_rgba_notification(peer_id, remote_display, consumer_id);
    report();
}

pub fn remove_consumer(peer_id: &str, consumer_id: &str) {
    registry()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .remove_consumer(peer_id, consumer_id);
}

pub struct DecodeWorkerGuard {
    _private: (),
}

impl DecodeWorkerGuard {
    pub fn new() -> Self {
        WORKERS_STARTED.fetch_add(1, Ordering::Relaxed);
        WORKERS_ACTIVE.fetch_add(1, Ordering::Relaxed);
        Self { _private: () }
    }
}

impl Drop for DecodeWorkerGuard {
    fn drop(&mut self) {
        WORKERS_ACTIVE.fetch_sub(1, Ordering::Relaxed);
        report();
    }
}

pub fn video_packet() {
    VIDEO_PACKETS.fetch_add(1, Ordering::Relaxed);
    report();
}
pub fn decoded_batch() {
    DECODED_BATCHES.fetch_add(1, Ordering::Relaxed);
    report();
}
pub fn texture_upload() {
    TEXTURE_UPLOADS.fetch_add(1, Ordering::Relaxed);
    report();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn p0_one_source_fans_out_and_removing_consumer_preserves_counts() {
        let mut registry = StreamMetricsRegistry::default();
        let now = Instant::now();
        registry.record_decoded("peer-a", 0, now);
        registry.record_texture_upload("peer-a", 0, "win-tv1");
        registry.record_texture_upload("peer-a", 0, "win-tv2");
        registry.record_texture_upload("peer-b", 0, "win-tv2");
        let before = registry.snapshots_at(now);
        assert_eq!(before[0].decoded_batches, 1);
        assert_eq!(before[0].texture_uploads_accepted, 2);
        assert_eq!(before[0].consumers, 2);
        registry.remove_consumer("peer-a", "win-tv2");
        registry.remove_consumer("missing", "win-tv1");
        let after = registry.snapshots_at(now);
        assert_eq!(after[0].consumers, 1);
        assert_eq!(after[0].texture_uploads_accepted, 2);
        assert_eq!(after[0].decoded_batches, 1);
        assert_eq!(after[1].consumers, 1);
    }

    #[test]
    fn p0_sources_and_remote_displays_have_independent_counts_and_ages() {
        let mut registry = StreamMetricsRegistry::default();
        let now = Instant::now();
        registry.record_packet("peer-a", 0);
        registry.record_packet("peer-a", 1);
        registry.record_packet("peer-a", 1);
        registry.record_packet("peer-b", 0);
        assert!(registry
            .snapshots_at(now)
            .iter()
            .all(|s| s.last_frame_age_ms.is_none()));
        registry.record_decoded("peer-a", 0, now);
        registry.record_decoded("peer-a", 1, now + Duration::from_millis(40));
        registry.record_texture_upload("peer-a", 0, "win-tv1");
        registry.record_rgba_notification("peer-a", 1, "win-tv2");
        registry.record_rgba_notification("peer-a", 1, "win-tv2");
        registry.record_rgba_notification("peer-b", 0, "");
        let snapshots = registry.snapshots_at(now + Duration::from_millis(100));
        assert_eq!(snapshots.len(), 3);
        let a0 = &snapshots[0];
        let a1 = &snapshots[1];
        let b0 = &snapshots[2];
        assert_eq!((&a0.peer_id[..], a0.remote_display), ("peer-a", 0));
        assert_eq!(
            (
                a0.packets,
                a0.decoded_batches,
                a0.texture_uploads_accepted,
                a0.rgba_notifications_attempted,
                a0.consumers,
                a0.last_frame_age_ms
            ),
            (1, 1, 1, 0, 1, Some(100))
        );
        assert_eq!((&a1.peer_id[..], a1.remote_display), ("peer-a", 1));
        assert_eq!(
            (
                a1.packets,
                a1.decoded_batches,
                a1.texture_uploads_accepted,
                a1.rgba_notifications_attempted,
                a1.consumers,
                a1.last_frame_age_ms
            ),
            (2, 1, 0, 2, 1, Some(60))
        );
        assert_eq!((&b0.peer_id[..], b0.remote_display), ("peer-b", 0));
        assert_eq!(
            (
                b0.packets,
                b0.decoded_batches,
                b0.texture_uploads_accepted,
                b0.rgba_notifications_attempted,
                b0.consumers,
                b0.last_frame_age_ms
            ),
            (1, 0, 0, 1, 0, None)
        );
    }

    #[test]
    fn p0_uploads_and_decoded_batches_accumulate_each_call() {
        let uploads = TEXTURE_UPLOADS.load(Ordering::Relaxed);
        let batches = DECODED_BATCHES.load(Ordering::Relaxed);
        for n in 1..=5 {
            texture_upload();
            decoded_batch();
            assert_eq!(TEXTURE_UPLOADS.load(Ordering::Relaxed), uploads + n);
            assert_eq!(DECODED_BATCHES.load(Ordering::Relaxed), batches + n);
        }
    }
}
pub fn rgba_notification() {
    RGBA_NOTIFICATIONS.fetch_add(1, Ordering::Relaxed);
}

fn report() {
    hbb_common::throttled_log!(Duration::from_secs(1), info,
        "HONGWAI_P0_VIDEO packets={} workers_started={} workers_active={} decoded_batches={} texture_uploads_accepted={} rgba_notifications_attempted={}",
        VIDEO_PACKETS.load(Ordering::Relaxed),
        WORKERS_STARTED.load(Ordering::Relaxed),
        WORKERS_ACTIVE.load(Ordering::Relaxed),
        DECODED_BATCHES.load(Ordering::Relaxed),
        TEXTURE_UPLOADS.load(Ordering::Relaxed),
        RGBA_NOTIFICATIONS.load(Ordering::Relaxed));
    static STREAM_REPORT: hbb_common::log_throttle::LogThrottle =
        hbb_common::log_throttle::LogThrottle::new(Duration::from_secs(1));
    if STREAM_REPORT.due().is_some() {
        for stream in stream_snapshots() {
            let peer: String = stream
                .peer_id
                .chars()
                .map(|c| if c.is_whitespace() { '_' } else { c })
                .collect();
            let age = stream
                .last_frame_age_ms
                .map(|ms| ms.to_string())
                .unwrap_or_else(|| "na".to_owned());
            hbb_common::log::info!(
                "HONGWAI_P0_STREAM peer={} remote_display={} packets={} decoded_batches={} texture_uploads_accepted={} rgba_notifications_attempted={} consumers={} last_frame_age_ms={}",
                peer, stream.remote_display, stream.packets, stream.decoded_batches,
                stream.texture_uploads_accepted, stream.rgba_notifications_attempted,
                stream.consumers, age);
        }
    }
}
