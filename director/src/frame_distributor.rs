use std::collections::HashMap;
use std::fmt;
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};
use crate::source_registry::age_ms;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PixelFormat {
    /// Literal memory bytes [B, G, R, A].
    Bgra8,
    /// Literal memory bytes [R, G, B, A].
    Rgba8,
    /// scrap/libyuv ABGR register order: little-endian memory [R, G, B, A].
    Abgr8,
    /// scrap/libyuv ARGB register order: little-endian memory [B, G, R, A].
    Argb8,
    Nv12,
}
impl PixelFormat {
    /// NV12 requires even dimensions and a shared luma/chroma stride.
    pub fn min_buffer_len(self, width: u32, height: u32, stride: u32) -> Result<usize, FrameError> {
        if width == 0 || height == 0 { return Err(FrameError::InvalidDimensions); }
        let (w,h,s) = (width as usize, height as usize, stride as usize);
        let rows = match self {
            Self::Bgra8 | Self::Rgba8 | Self::Abgr8 | Self::Argb8 => {
                let minimum = w.checked_mul(4).ok_or(FrameError::InvalidStride)?;
                if s < minimum { return Err(FrameError::InvalidStride); } h
            }
            Self::Nv12 => {
                if width % 2 != 0 || height % 2 != 0 { return Err(FrameError::InvalidDimensions); }
                if s < w { return Err(FrameError::InvalidStride); }
                h.checked_add(h / 2).ok_or(FrameError::InvalidDimensions)?
            }
        };
        s.checked_mul(rows).ok_or(FrameError::InvalidDimensions)
    }
}
#[derive(Debug)]
pub struct FrameInput { pub remote_display: usize, pub width: u32, pub height: u32, pub stride: u32, pub format: PixelFormat, pub bytes: Vec<u8> }
#[derive(Debug)]
pub struct VideoFrameBuffer { pub source_id: String, pub remote_display: usize, pub frame_seq: u64,
    pub width: u32, pub height: u32, pub stride: u32, pub format: PixelFormat, pub received_at: Instant, pub bytes: Vec<u8> }
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FrameError { InvalidSourceId, InvalidDimensions, InvalidStride, BufferTooSmall }
impl fmt::Display for FrameError { fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { write!(f, "{self:?}") } }
impl std::error::Error for FrameError {}
#[derive(Debug)]
pub enum ConsumerFrameState {
    Waiting,
    Fresh { frame: Arc<VideoFrameBuffer>, skipped: u64 },
    Unchanged { frame: Arc<VideoFrameBuffer> },
    Stale { frame_seq: u64, age_ms: u64, last_frame: Arc<VideoFrameBuffer> },
}
#[derive(Debug, Clone)]
pub struct SourceChannelStats { pub source_id: String, pub published_frames: u64, pub latest_seq: u64,
    pub active_consumers: usize, pub is_stale: bool, pub last_frame_age_ms: Option<u64> }
#[derive(Default)]
struct ChannelState { latest: Option<Arc<VideoFrameBuffer>>, published: u64, consumers: usize, closed: bool }
#[derive(Default)]
struct Channel { state: Mutex<ChannelState>, changed: Condvar }
#[derive(Clone, Default)]
pub struct FrameDistributor { channels: Arc<Mutex<HashMap<String, Arc<Channel>>>> }
impl FrameDistributor {
    pub fn new() -> Self { Self::default() }
    pub fn publish(&self, source_id: &str, input: FrameInput, now: Instant) -> Result<Arc<VideoFrameBuffer>, FrameError> {
        validate_id(source_id)?;
        if input.bytes.len() < input.format.min_buffer_len(input.width, input.height, input.stride)? { return Err(FrameError::BufferTooSmall); }
        // Map lock serializes removal with publication/subscription; consumers only lock their channel.
        let mut channels = self.channels.lock().unwrap_or_else(|e| e.into_inner());
        let channel = channels.entry(source_id.into()).or_default().clone();
        let mut state = channel.state.lock().unwrap_or_else(|e| e.into_inner());
        let seq = state.published.checked_add(1).expect("frame sequence exhausted");
        let frame = Arc::new(VideoFrameBuffer { source_id: source_id.into(), remote_display: input.remote_display,
            frame_seq: seq, width: input.width, height: input.height, stride: input.stride,
            format: input.format, received_at: now, bytes: input.bytes });
        state.published = seq;
        let old = state.latest.replace(frame.clone());
        drop(state); drop(channels);
        channel.changed.notify_all();
        drop(old);
        Ok(frame)
    }
    pub fn subscribe(&self, source_id: &str, consumer_id: impl Into<String>) -> Result<FrameSubscription, FrameError> {
        validate_id(source_id)?;
        let mut channels = self.channels.lock().unwrap_or_else(|e| e.into_inner());
        let channel = channels.entry(source_id.into()).or_default().clone();
        channel.state.lock().unwrap_or_else(|e| e.into_inner()).consumers += 1;
        Ok(FrameSubscription { source_id: source_id.into(), consumer_id: consumer_id.into(), channel, last_seen_seq: 0, dropped: 0 })
    }
    pub fn source_stats(&self, source_id: &str, now: Instant, stale_after: Duration) -> Option<SourceChannelStats> {
        let channels = self.channels.lock().unwrap_or_else(|e| e.into_inner());
        let state = channels.get(source_id)?.state.lock().unwrap_or_else(|e| e.into_inner());
        Some(SourceChannelStats { source_id: source_id.into(), published_frames: state.published,
            latest_seq: state.published, active_consumers: state.consumers,
            is_stale: state.latest.as_ref().map_or(false, |f| now.saturating_duration_since(f.received_at) > stale_after),
            last_frame_age_ms: state.latest.as_ref().map(|f| age_ms(now, f.received_at)) })
    }
    pub fn remove_source(&self, source_id: &str) -> bool {
        let channel = self.channels.lock().unwrap_or_else(|e| e.into_inner()).remove(source_id);
        if let Some(channel) = channel {
            channel.state.lock().unwrap_or_else(|e| e.into_inner()).closed = true;
            channel.changed.notify_all(); true
        } else { false }
    }
}
fn validate_id(id: &str) -> Result<(), FrameError> { if id.trim().is_empty() { Err(FrameError::InvalidSourceId) } else { Ok(()) } }
pub struct FrameSubscription { source_id: String, consumer_id: String, channel: Arc<Channel>, last_seen_seq: u64, dropped: u64 }
impl FrameSubscription {
    pub fn source_id(&self) -> &str { &self.source_id }
    pub fn consumer_id(&self) -> &str { &self.consumer_id }
    pub fn dropped_frames(&self) -> u64 { self.dropped }
    fn observe(&mut self, seq: u64) -> u64 {
        let skipped = if self.last_seen_seq == 0 { 0 } else { seq.saturating_sub(self.last_seen_seq).saturating_sub(1) };
        self.last_seen_seq = seq; self.dropped = self.dropped.saturating_add(skipped); skipped
    }
    pub fn poll_latest(&mut self, now: Instant, stale_after: Duration) -> ConsumerFrameState {
        let frame = self.channel.state.lock().unwrap_or_else(|e| e.into_inner()).latest.clone();
        let frame = match frame { Some(f) => f, None => return ConsumerFrameState::Waiting };
        if now.saturating_duration_since(frame.received_at) > stale_after {
            return ConsumerFrameState::Stale { frame_seq: frame.frame_seq, age_ms: age_ms(now, frame.received_at), last_frame: frame };
        }
        if frame.frame_seq > self.last_seen_seq {
            let skipped = self.observe(frame.frame_seq); ConsumerFrameState::Fresh { frame, skipped }
        } else { ConsumerFrameState::Unchanged { frame } }
    }
    pub fn wait_next(&mut self, timeout: Duration) -> Option<Arc<VideoFrameBuffer>> {
        let channel = self.channel.clone();
        let state = channel.state.lock().unwrap_or_else(|e| e.into_inner());
        let (state, _) = channel.changed.wait_timeout_while(state, timeout,
            |s| !s.closed && s.latest.as_ref().map_or(true, |f| f.frame_seq <= self.last_seen_seq))
            .unwrap_or_else(|e| e.into_inner());
        if state.closed { return None; }
        let frame = state.latest.as_ref().filter(|f| f.frame_seq > self.last_seen_seq)?.clone();
        drop(state); self.observe(frame.frame_seq); Some(frame)
    }
}
impl Drop for FrameSubscription {
    fn drop(&mut self) { self.channel.state.lock().unwrap_or_else(|e| e.into_inner()).consumers -= 1; }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn input() -> FrameInput { FrameInput { remote_display: 2, width: 2, height: 2, stride: 8, format: PixelFormat::Bgra8, bytes: vec![0;16] } }
    fn fresh(s: &mut FrameSubscription, now: Instant) -> (Arc<VideoFrameBuffer>, u64) {
        match s.poll_latest(now, Duration::from_secs(2)) { ConsumerFrameState::Fresh { frame, skipped } => (frame, skipped), x => panic!("{x:?}") }
    }
    #[test]
    fn fanout_slow_consumer_and_hot_switch() {
        let d = FrameDistributor::new(); let now = Instant::now();
        let mut a = d.subscribe("src-a", "tv1").unwrap();
        let mut b = d.subscribe("src-a", "tv2").unwrap();
        let mut c = d.subscribe("src-a", "preview").unwrap();
        assert!(matches!(a.poll_latest(now, Duration::ZERO), ConsumerFrameState::Waiting));
        let published = d.publish("src-a", input(), now).unwrap();
        for s in [&mut a, &mut b, &mut c] { let (f,n) = fresh(s, now); assert!(Arc::ptr_eq(&published, &f)); assert_eq!(n,0); }
        for _ in 2..=10 { d.publish("src-a", input(), now).unwrap(); assert_eq!(fresh(&mut a,now).1,0); }
        assert_eq!(fresh(&mut b,now).1,8); assert_eq!(b.dropped_frames(),8);
        let warm = d.publish("src-b",input(),now).unwrap(); drop(b);
        assert_eq!(d.source_stats("src-a",now,Duration::ZERO).unwrap().active_consumers,2);
        let mut b = d.subscribe("src-b","tv2").unwrap();
        assert!(Arc::ptr_eq(&warm,&fresh(&mut b,now).0));
        assert_eq!(b.source_id(),"src-b"); assert_eq!(b.consumer_id(),"tv2");
        drop(b); assert_eq!(d.source_stats("src-b",now,Duration::ZERO).unwrap().active_consumers,0);
    }
    #[test]
    fn stale_boundaries_and_validation() {
        let d = FrameDistributor::new(); let now = Instant::now(); let limit = Duration::from_secs(2);
        let mut s = d.subscribe("s","tv").unwrap(); d.publish("s",input(),now).unwrap();
        fresh(&mut s,now+limit);
        assert!(matches!(s.poll_latest(now+limit,limit),ConsumerFrameState::Unchanged { .. }));
        match s.poll_latest(now+limit+Duration::from_millis(1),limit) {
            ConsumerFrameState::Stale { frame_seq,age_ms,.. } => { assert_eq!(frame_seq,1); assert_eq!(age_ms,2001); }, x => panic!("{x:?}")
        }
        assert!(d.source_stats("s",now+limit+Duration::from_millis(1),limit).unwrap().is_stale);
        assert!(matches!(d.publish(" ",input(),now),Err(FrameError::InvalidSourceId)));
        let mut i = input(); i.width=0; assert!(matches!(d.publish("s",i,now),Err(FrameError::InvalidDimensions)));
        let mut i = input(); i.stride=7; assert!(matches!(d.publish("s",i,now),Err(FrameError::InvalidStride)));
        let mut i = input(); i.bytes.pop(); assert!(matches!(d.publish("s",i,now),Err(FrameError::BufferTooSmall)));
        assert_eq!(PixelFormat::Nv12.min_buffer_len(2,2,2),Ok(6));
        assert_eq!(PixelFormat::Nv12.min_buffer_len(3,2,3),Err(FrameError::InvalidDimensions));
        assert_eq!(PixelFormat::Nv12.min_buffer_len(2,2,1),Err(FrameError::InvalidStride));
        assert_eq!(PixelFormat::Rgba8.min_buffer_len(2,2,12),Ok(24));
        assert!(PixelFormat::Bgra8.min_buffer_len(u32::MAX,2,u32::MAX).is_err());
    }
    #[test]
    fn concurrent_publish_poll_and_wait() {
        let d = FrameDistributor::new(); let barrier = Arc::new(std::sync::Barrier::new(5));
        let mut threads = Vec::new();
        for n in 0..4 {
            let mut s = d.subscribe("s",format!("tv{n}")).unwrap(); let barrier=barrier.clone();
            threads.push(std::thread::spawn(move || {
                barrier.wait(); let mut last=0;
                while last < 100 {
                    let frame=s.wait_next(Duration::from_secs(2)).expect("publisher must advance");
                    assert!(frame.frame_seq>last); last=frame.frame_seq;
                    match s.poll_latest(Instant::now(),Duration::from_secs(60)) {
                        ConsumerFrameState::Fresh { frame,.. } | ConsumerFrameState::Unchanged { frame } => { assert!(frame.frame_seq>=last); last=frame.frame_seq; }, x=>panic!("{x:?}")
                    }
                }
            }));
        }
        let publisher=d.clone();
        let p=std::thread::spawn(move || { barrier.wait(); for _ in 0..100 { publisher.publish("s",input(),Instant::now()).unwrap(); } });
        p.join().unwrap(); for t in threads { t.join().unwrap(); }
        assert_eq!(d.source_stats("s",Instant::now(),Duration::from_secs(60)).unwrap().active_consumers,0);
    }
    #[test]
    fn wait_timeout_removal_and_recreation() {
        let d=FrameDistributor::new(); let mut s=d.subscribe("s","tv").unwrap();
        assert!(s.wait_next(Duration::from_millis(1)).is_none());
        let barrier=Arc::new(std::sync::Barrier::new(2)); let b=barrier.clone();
        let waiter=std::thread::spawn(move || { b.wait(); assert!(s.wait_next(Duration::from_secs(1)).is_none()); });
        barrier.wait(); assert!(d.remove_source("s")); assert!(!d.remove_source("s")); waiter.join().unwrap();
        assert!(d.source_stats("s",Instant::now(),Duration::ZERO).is_none());
        assert_eq!(d.publish("s",input(),Instant::now()).unwrap().frame_seq,1);
    }
}
