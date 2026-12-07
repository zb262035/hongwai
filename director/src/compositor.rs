//! Deterministic CPU compositor. Frames are read without copying their buffers.
//!
//! Bgra8/Rgba8 name literal byte order. Abgr8/Argb8 retain scrap/libyuv's
//! register-order names on little-endian senders: ABGR = [R,G,B,A], ARGB =
//! [B,G,R,A]. This is confirmed by scrap/common/convert.rs mapping Pixfmt::RGBA
//! to ABGRToI420 and Pixfmt::BGRA to ARGBToI420, and common/mod.rs mapping
//! ImageFormat::ABGR to I420ToABGR. These are NOT literal [A,B,G,R]/[A,R,G,B].
//! All live pixels become opaque BGRA; input alpha is deliberately ignored.
use crate::{ConsumerFrameState, FitMode, FrameError, LayoutError, LayoutSpec, NormalizedRect, PixelFormat, VideoFrameBuffer};
use std::collections::BTreeMap;
use std::fmt;
use std::sync::Arc;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OverlayBitmap { pub width:u32, pub height:u32, pub bgra:Vec<u8> }
impl OverlayBitmap {
    pub fn new(width:u32,height:u32,bgra:Vec<u8>)->Result<Self,CompositorError> {let b=Self{width,height,bgra};b.validate()?;Ok(b)}
    pub fn validate(&self)->Result<(),CompositorError> {
        if !(1..=640).contains(&self.width) || !(1..=640).contains(&self.height) || self.width*self.height>65536 || self.bgra.len()!=self.width as usize*self.height as usize*4 {return Err(CompositorError::InvalidOverlay)} Ok(())
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RegionOverlay {pub bitmap:Arc<OverlayBitmap>,pub x_permille:u16,pub y_permille:u16,pub width_permille:u16,pub opacity:u8}


#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CanvasBuffer { pub width:u32, pub height:u32, pub bgra:Vec<u8> }
impl CanvasBuffer {
    /// Coordinates must lie inside this canvas.
    pub fn pixel_at(&self,x:u32,y:u32)->[u8;4] {
        assert!(x<self.width && y<self.height,"pixel outside canvas");
        let offset=(y as usize*self.width as usize+x as usize)*4;
        self.bgra[offset..offset+4].try_into().expect("valid canvas buffer")
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RegionRenderStatus {
    Rendered {source_id:String,frame_seq:u64}, Waiting {source_id:String},
    Stale {source_id:String,frame_seq:u64,age_ms:u64},
    UnsupportedFormat {source_id:String,format:PixelFormat},
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompositeReport {pub canvas:CanvasBuffer,pub layout_revision:u64,pub regions:Vec<(String,RegionRenderStatus)>}
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ScaleMode { #[default] Nearest, Bilinear }
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompositorConfig {pub scale_mode:ScaleMode,pub background_bgra:[u8;4],pub waiting_bgra:[u8;4],pub stale_bgra:[u8;4]}
impl Default for CompositorConfig {
    fn default()->Self {Self {scale_mode:ScaleMode::Nearest,background_bgra:[24,18,15,255],waiting_bgra:[96,48,24,255],stale_bgra:[24,64,160,255]}}
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompositorError {
    InvalidOverlay, InvalidCanvasDimensions, InvalidLayout(LayoutError), InvalidFrame(FrameError),
    UnsupportedPixelFormat(PixelFormat), SourceMismatch {expected:String,actual:String},
}
impl fmt::Display for CompositorError {fn fmt(&self,f:&mut fmt::Formatter<'_>)->fmt::Result {write!(f,"{self:?}")}}
impl std::error::Error for CompositorError {}

/// Convert exactly one pixel using the byte-order conventions above.
pub fn pixel_to_bgra(format:PixelFormat,pixel:[u8;4])->Result<[u8;4],CompositorError> {
    match format {
        PixelFormat::Bgra8|PixelFormat::Argb8=>Ok([pixel[0],pixel[1],pixel[2],255]),
        PixelFormat::Rgba8|PixelFormat::Abgr8=>Ok([pixel[2],pixel[1],pixel[0],255]),
        PixelFormat::Nv12=>Err(CompositorError::UnsupportedPixelFormat(format)),
    }
}
fn canvas_len(w:u32,h:u32)->Result<usize,CompositorError> {
    if w==0 || h==0 || w>7680 || h>4320 {return Err(CompositorError::InvalidCanvasDimensions)}
    (w as usize).checked_mul(h as usize).and_then(|n|n.checked_mul(4)).ok_or(CompositorError::InvalidCanvasDimensions)
}
#[derive(Clone,Copy)]
struct Rect {x:u32,y:u32,w:u32,h:u32}
fn destination(rect:NormalizedRect,w:u32,h:u32)->Rect {
    // Shared normalized edges floor to the same pixel, avoiding seams in grids.
    // Layout validation already guarantees finite, positive in-bounds extents.
    let x=(rect.x*w as f64).floor().clamp(0.0,w as f64) as u32;
    let y=(rect.y*h as f64).floor().clamp(0.0,h as f64) as u32;
    let right=((rect.x+rect.w)*w as f64).floor().clamp(x as f64,w as f64) as u32;
    let bottom=((rect.y+rect.h)*h as f64).floor().clamp(y as f64,h as f64) as u32;
    Rect {x,y,w:right-x,h:bottom-y}
}
fn put(canvas:&mut CanvasBuffer,x:u32,y:u32,pixel:[u8;4]) {
    let offset=(y as usize*canvas.width as usize+x as usize)*4;canvas.bgra[offset..offset+4].copy_from_slice(&pixel);
}
fn fill(canvas:&mut CanvasBuffer,rect:Rect,pixel:[u8;4]) {
    let width=canvas.width as usize;
    let row_bytes=rect.w as usize*4;
    for y in rect.y..rect.y+rect.h {
        let start=(y as usize*width+rect.x as usize)*4;
        for out in canvas.bgra[start..start+row_bytes].chunks_exact_mut(4) {
            out.copy_from_slice(&pixel);
        }
    }
}
fn placeholder(canvas:&mut CanvasBuffer,rect:Rect,color:[u8;4]) {
    fill(canvas,rect,color);
    // One-pixel inverted border remains distinct even for custom white/black fills.
    let border=[255-color[0],255-color[1],255-color[2],255];
    for y in 0..rect.h {for x in 0..rect.w {
        if x==0 || y==0 || x+1==rect.w || y+1==rect.h {put(canvas,rect.x+x,rect.y+y,border);}
    }}
}
pub struct Compositor;
impl Compositor {
    pub fn compose_layout(canvas_w:u32,canvas_h:u32,layout:&LayoutSpec,revision:u64,sources:&BTreeMap<String,ConsumerFrameState>,config:&CompositorConfig)->Result<CompositeReport,CompositorError> {
        Self::compose_layout_with_overlays(canvas_w,canvas_h,layout,revision,sources,config,&BTreeMap::new())
    }
    pub fn compose_layout_with_overlays(canvas_w:u32,canvas_h:u32,layout:&LayoutSpec,revision:u64,sources:&BTreeMap<String,ConsumerFrameState>,config:&CompositorConfig,overlays:&BTreeMap<String,RegionOverlay>)->Result<CompositeReport,CompositorError> {
        let length=canvas_len(canvas_w,canvas_h)?;
        layout.validate().map_err(CompositorError::InvalidLayout)?;
        let mut canvas=CanvasBuffer {width:canvas_w,height:canvas_h,bgra:vec![0;length]};
        fill(&mut canvas,Rect {x:0,y:0,w:canvas_w,h:canvas_h},config.background_bgra);
        let mut regions=Vec::new();
        for region in layout.regions_by_z() {
            let rect=destination(region.rect,canvas_w,canvas_h);
            let status=match sources.get(&region.source_id) {
                None|Some(ConsumerFrameState::Waiting)=>{
                    placeholder(&mut canvas,rect,config.waiting_bgra);
                    RegionRenderStatus::Waiting {source_id:region.source_id.clone()}
                },
                Some(ConsumerFrameState::Stale {frame_seq,age_ms,..})=>{
                    // Never reuse the frozen stale image as if it were live.
                    placeholder(&mut canvas,rect,config.stale_bgra);
                    RegionRenderStatus::Stale {source_id:region.source_id.clone(),frame_seq:*frame_seq,age_ms:*age_ms}
                },
                Some(ConsumerFrameState::Fresh {frame,..}|ConsumerFrameState::Unchanged {frame})=>{
                    if frame.source_id!=region.source_id {return Err(CompositorError::SourceMismatch {expected:region.source_id,actual:frame.source_id.clone()})}
                    if frame.format==PixelFormat::Nv12 {
                        placeholder(&mut canvas,rect,config.stale_bgra);
                        RegionRenderStatus::UnsupportedFormat {source_id:region.source_id.clone(),format:frame.format}
                    } else {
                        render(&mut canvas,rect,frame,region.fit,config.background_bgra,config.scale_mode)?;
                        RegionRenderStatus::Rendered {source_id:region.source_id.clone(),frame_seq:frame.frame_seq}
                    }
                },
            };
            if rect.w>0 && rect.h>0 {if let Some(overlay)=overlays.get(&region.source_id) {render_overlay(&mut canvas,rect,overlay)?;}}
            regions.push((region.region_id,status));
        }
        Ok(CompositeReport {canvas,layout_revision:revision,regions})
    }
    pub fn compose_single(canvas_w:u32,canvas_h:u32,source_id:&str,state:&ConsumerFrameState,fit:FitMode,config:&CompositorConfig)->Result<CompositeReport,CompositorError> {
        let mut layout=LayoutSpec::single(source_id).map_err(CompositorError::InvalidLayout)?;layout.regions[0].fit=fit;
        // The input state can contain a large Arc frame; copy only the handle.
        let owned=match state {
            ConsumerFrameState::Waiting=>ConsumerFrameState::Waiting,
            ConsumerFrameState::Fresh {frame,skipped}=>ConsumerFrameState::Fresh {frame:frame.clone(),skipped:*skipped},
            ConsumerFrameState::Unchanged {frame}=>ConsumerFrameState::Unchanged {frame:frame.clone()},
            ConsumerFrameState::Stale {frame_seq,age_ms,last_frame}=>ConsumerFrameState::Stale {frame_seq:*frame_seq,age_ms:*age_ms,last_frame:last_frame.clone()},
        };
        Self::compose_layout(canvas_w,canvas_h,&layout,0,&BTreeMap::from([(source_id.into(),owned)]),config)
    }
}
// Each axis represents the source pixel-edge coordinate as
// (origin_numerator + (2*i+1)*span) / denominator. Cover retains its
// fractional centered crop rather than rounding a source viewport to pixels.
#[derive(Clone,Copy)]
struct SampleAxis {origin_numerator:u64,span:u64,denominator:u64,limit:u64}
impl SampleAxis {
    fn numerator(self,i:u32)->u64 {self.origin_numerator+(2*i as u64+1)*self.span}
    fn nearest(self,i:u32)->usize {(self.numerator(i)/self.denominator).min(self.limit-1) as usize}
    fn bilinear(self,i:u32)->(usize,usize,u32) {
        // Round to Q8 before subtracting half a pixel; clamp at image edges.
        // u64 safely holds these products even for u32 source dimensions and
        // the maximum 7680x4320 canvas. Blends total at most 255*65536.
        let fixed=((self.numerator(i)*256+self.denominator/2)/self.denominator)
            .saturating_sub(128).min((self.limit-1)*256);
        let low=(fixed/256) as usize;
        (low,(low+1).min(self.limit as usize-1),(fixed%256) as u32)
    }
}
fn render(canvas:&mut CanvasBuffer,mut dst:Rect,frame:&VideoFrameBuffer,fit:FitMode,background:[u8;4],scale_mode:ScaleMode)->Result<(),CompositorError> {
    if frame.format==PixelFormat::Nv12 {return Err(CompositorError::UnsupportedPixelFormat(frame.format))}
    let minimum=frame.format.min_buffer_len(frame.width,frame.height,frame.stride).map_err(CompositorError::InvalidFrame)?;
    if frame.bytes.len()<minimum {return Err(CompositorError::InvalidFrame(FrameError::BufferTooSmall))}
    if dst.w==0 || dst.h==0 {return Ok(())}
    let region=dst;
    let (sw,sh)=(frame.width as u64,frame.height as u64);
    if fit==FitMode::Contain {
        let (w,h)=if dst.w as u64*sh<=dst.h as u64*sw {
            (dst.w,((dst.w as u64*sh/sw) as u32).max(1))
        } else {(((dst.h as u64*sw/sh) as u32).max(1),dst.h)};
        dst.x+=(dst.w-w)/2;dst.y+=(dst.h-h)/2;dst.w=w;dst.h=h;
    }
    // Clear only bars, including when this region overlays another source.
    if dst.h<region.h {
        fill(canvas,Rect {h:dst.y-region.y,..region},background);
        fill(canvas,Rect {y:dst.y+dst.h,h:region.y+region.h-dst.y-dst.h,..region},background);
    }
    if dst.w<region.w {
        fill(canvas,Rect {y:dst.y,h:dst.h,w:dst.x-region.x,..region},background);
        fill(canvas,Rect {x:dst.x+dst.w,y:dst.y,h:dst.h,w:region.x+region.w-dst.x-dst.w},background);
    }
    let is_bgra_or_rgba=matches!(frame.format,PixelFormat::Bgra8|PixelFormat::Rgba8);
    if dst.w==frame.width && dst.h==frame.height && is_bgra_or_rgba {
        let row_bytes=dst.w as usize*4;
        let swap_rb=frame.format==PixelFormat::Rgba8;
        for y in 0..dst.h as usize {
            let input=y*frame.stride as usize;
            let output=((dst.y as usize+y)*canvas.width as usize+dst.x as usize)*4;
            let dst_row=&mut canvas.bgra[output..output+row_bytes];
            let src_row=&frame.bytes[input..input+row_bytes];
            if swap_rb {
                for (out,src) in dst_row.chunks_exact_mut(4).zip(src_row.chunks_exact(4)) {
                    out.copy_from_slice(&[src[2],src[1],src[0],255]);
                }
            } else {
                dst_row.copy_from_slice(src_row);
                for alpha in dst_row.iter_mut().skip(3).step_by(4) {
                    *alpha=255;
                }
            }
        }
        return Ok(());
    }
    if scale_mode==ScaleMode::Bilinear && is_bgra_or_rgba
        && frame.width as u64==dst.w as u64*2 && frame.height as u64==dst.h as u64*2
    {
        render_half_fast(canvas,dst,frame,frame.format==PixelFormat::Rgba8);
        return Ok(());
    }
    let (dw,dh)=(dst.w as u64,dst.h as u64);
    let mut ax=SampleAxis {origin_numerator:0,span:sw,denominator:2*dw,limit:sw};
    let mut ay=SampleAxis {origin_numerator:0,span:sh,denominator:2*dh,limit:sh};
    if fit==FitMode::Cover && sw*dh>sh*dw {
        ax=SampleAxis {origin_numerator:sw*dh-sh*dw,span:sh,denominator:2*dh,limit:sw};
    } else if fit==FitMode::Cover && sw*dh<sh*dw {
        ay=SampleAxis {origin_numerator:sh*dw-sw*dh,span:sw,denominator:2*dw,limit:sh};
    }
    let swap_rb=matches!(frame.format,PixelFormat::Rgba8|PixelFormat::Abgr8);
    let channels=if swap_rb {[2,1,0]} else {[0,1,2]};
    let stride=frame.stride as usize;
    match scale_mode {
        ScaleMode::Nearest=>{
            let columns:Vec<usize>=(0..dst.w).map(|x|ax.nearest(x)*4).collect();
            for y in 0..dst.h {
                let row=ay.nearest(y)*stride;
                let start=((dst.y+y) as usize*canvas.width as usize+dst.x as usize)*4;
                for (out,&x) in canvas.bgra[start..start+dst.w as usize*4].chunks_exact_mut(4).zip(&columns) {
                    let p=&frame.bytes[row+x..row+x+4];
                    out.copy_from_slice(&[p[channels[0]],p[1],p[channels[2]],255]);
                }
            }
        },
        ScaleMode::Bilinear=>{
            let columns:Vec<_>=(0..dst.w).map(|x| {let (a,b,w)=ax.bilinear(x);(a*4,b*4,w)}).collect();
            for y in 0..dst.h {
                let (y0,y1,wy)=ay.bilinear(y);
                let (row0,row1)=(y0*stride,y1*stride);
                let start=((dst.y+y) as usize*canvas.width as usize+dst.x as usize)*4;
                for (out,&(x0,x1,wx)) in canvas.bgra[start..start+dst.w as usize*4].chunks_exact_mut(4).zip(&columns) {
                    let weights=[(256-wx)*(256-wy),wx*(256-wy),(256-wx)*wy,wx*wy];
                    for (c,&channel) in channels.iter().enumerate() {
                        let sum=frame.bytes[row0+x0+channel] as u32*weights[0]
                            +frame.bytes[row0+x1+channel] as u32*weights[1]
                            +frame.bytes[row1+x0+channel] as u32*weights[2]
                            +frame.bytes[row1+x1+channel] as u32*weights[3];
                        out[c]=((sum+32768)>>16) as u8;
                    }
                    out[3]=255;
                }
            }
        },
    }
    Ok(())
}

// At exactly half size the bilinear kernel has four equal weights (128*128 each).
fn render_half_fast(canvas:&mut CanvasBuffer,dst:Rect,frame:&VideoFrameBuffer,swap_rb:bool) {
    let channels=if swap_rb {[2,1,0]} else {[0,1,2]};
    let output_width=dst.w as usize*4;
    let input_width=output_width*2;
    let stride=frame.stride as usize;
    for y in 0..dst.h as usize {
        let top=frame.bytes[y*2*stride..y*2*stride+input_width].chunks_exact(8);
        let bottom_start=(y*2+1)*stride;
        let bottom=frame.bytes[bottom_start..bottom_start+input_width].chunks_exact(8);
        let start=((dst.y as usize+y)*canvas.width as usize+dst.x as usize)*4;
        let output=canvas.bgra[start..start+output_width].chunks_exact_mut(4);
        for ((pixel,a),b) in output.zip(top).zip(bottom) {
            for (dst_c,&src_c) in channels.iter().enumerate() {
                let sum=u16::from(a[src_c])+u16::from(a[src_c+4])
                    +u16::from(b[src_c])+u16::from(b[src_c+4]);
                pixel[dst_c]=((sum+2)/4) as u8;
            }
            pixel[3]=255;
        }
    }
}

/// Windows 32-bit BI_RGB BMP, top-down BGRA rows (no row padding required).
/// Invalid externally constructed canvases return an empty buffer.
pub fn encode_bmp_bgra(canvas:&CanvasBuffer)->Vec<u8> {
    let length=match canvas_len(canvas.width,canvas.height) {Ok(n) if n==canvas.bgra.len()=>n,_=>return Vec::new()};
    let mut bmp=Vec::with_capacity(54+length);
    bmp.extend_from_slice(b"BM");bmp.extend_from_slice(&((54+length) as u32).to_le_bytes());
    bmp.extend_from_slice(&[0;4]);bmp.extend_from_slice(&54u32.to_le_bytes());
    bmp.extend_from_slice(&40u32.to_le_bytes());bmp.extend_from_slice(&(canvas.width as i32).to_le_bytes());
    bmp.extend_from_slice(&(-(canvas.height as i32)).to_le_bytes());bmp.extend_from_slice(&1u16.to_le_bytes());
    bmp.extend_from_slice(&32u16.to_le_bytes());bmp.extend_from_slice(&0u32.to_le_bytes());
    bmp.extend_from_slice(&(length as u32).to_le_bytes());bmp.extend_from_slice(&[0;16]);bmp.extend_from_slice(&canvas.bgra);bmp
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::LayoutRegion;
    use std::sync::Arc;
    use std::time::Instant;
    const RED:[u8;4]=[0,0,255,255];
    const GREEN:[u8;4]=[0,255,0,255];
    const BLUE:[u8;4]=[255,0,0,255];
    fn frame(id:&str,w:u32,h:u32,pixels:&[[u8;4]])->Arc<VideoFrameBuffer> {
        Arc::new(VideoFrameBuffer {source_id:id.into(),remote_display:9,frame_seq:42,width:w,height:h,
            stride:w*4,format:PixelFormat::Bgra8,received_at:Instant::now(),bytes:pixels.iter().flatten().copied().collect()})
    }
    fn state(frame:Arc<VideoFrameBuffer>)->ConsumerFrameState {ConsumerFrameState::Fresh {frame,skipped:0}}
    fn single(w:u32,h:u32,frame:Arc<VideoFrameBuffer>,fit:FitMode)->CanvasBuffer {
        Compositor::compose_single(w,h,&frame.source_id,&state(frame.clone()),fit,&CompositorConfig::default()).unwrap().canvas
    }
    fn bilinear(w:u32,h:u32,f:Arc<VideoFrameBuffer>,fit:FitMode)->CanvasBuffer {
        let config=CompositorConfig {scale_mode:ScaleMode::Bilinear,..Default::default()};
        Compositor::compose_single(w,h,&f.source_id,&state(f.clone()),fit,&config).unwrap().canvas
    }
    #[test]
    fn bilinear_exact_stretch_and_rgb_formats() {
        let expected=[RED,[64,0,191,255],[191,0,64,255],BLUE];
        for format in [PixelFormat::Bgra8,PixelFormat::Rgba8,PixelFormat::Abgr8,PixelFormat::Argb8] {
            let mut f=frame("s",2,1,&[RED,BLUE]);
            let m=Arc::get_mut(&mut f).unwrap();m.format=format;m.stride=12;
            if matches!(format,PixelFormat::Rgba8|PixelFormat::Abgr8) {
                for p in m.bytes.chunks_exact_mut(4) {p.swap(0,2);}
            }
            m.bytes[3]=0;m.bytes[7]=17;m.bytes.extend_from_slice(&[99;4]);
            let canvas=bilinear(4,2,f,FitMode::Stretch);
            for y in 0..2 {for x in 0..4 {assert_eq!(canvas.pixel_at(x,y),expected[x as usize],"{format:?}");}}
        }
        let mut f=frame("s",2,2,&[]);let m=Arc::get_mut(&mut f).unwrap();
        m.format=PixelFormat::Nv12;m.stride=2;m.bytes=vec![0;6];
        let config=CompositorConfig {scale_mode:ScaleMode::Bilinear,..Default::default()};
        let report=Compositor::compose_single(4,4,"s",&state(f.clone()),FitMode::Stretch,&config).unwrap();
        assert!(matches!(report.regions[0].1,RegionRenderStatus::UnsupportedFormat {format:PixelFormat::Nv12,..}));
        let mut canvas=CanvasBuffer {width:4,height:4,bgra:vec![0;64]};
        assert_eq!(render(&mut canvas,Rect {x:0,y:0,w:4,h:4},&f,FitMode::Stretch,[0;4],ScaleMode::Bilinear),Err(CompositorError::UnsupportedPixelFormat(PixelFormat::Nv12)));
    }
    #[test]
    fn bilinear_uniform_and_single_pixel_invariance() {
        let color=[17,103,239,255];
        for (sw,sh,dw,dh) in [(1,1,9,7),(3,2,11,9),(7,9,3,2)] {
            for fit in [FitMode::Stretch,FitMode::Contain,FitMode::Cover] {
                let canvas=bilinear(dw,dh,frame("s",sw,sh,&vec![color;(sw*sh) as usize]),fit);
                for p in canvas.bgra.chunks_exact(4) {
                    assert!(p==color || (fit==FitMode::Contain && p==CompositorConfig::default().background_bgra));
                }
                assert_eq!(canvas.pixel_at(dw/2,dh/2),color);
            }
        }
    }
    #[test]
    fn bilinear_downscale_averages_both_axes() {
        let pixels:Vec<_>=(0..16).map(|i|[i*10,i*6,i*2,0]).collect();
        let canvas=bilinear(2,2,frame("s",4,4,&pixels),FitMode::Stretch);
        for (x,y,value) in [(0,0,25),(1,0,45),(0,1,105),(1,1,125)] {
            assert_eq!(canvas.pixel_at(x,y),[value,(value as u16*3/5) as u8,value/5,255]);
        }
    }
    #[test]
    fn bilinear_contain_bars_and_cover_center_crop() {
        let expected=[RED,[64,0,191,255],[191,0,64,255],BLUE];
        let bg=CompositorConfig::default().background_bgra;
        let horizontal=bilinear(4,4,frame("s",2,1,&[RED,BLUE]),FitMode::Contain);
        let vertical=bilinear(4,4,frame("s",1,2,&[RED,BLUE]),FitMode::Contain);
        for y in 0..4 {for x in 0..4 {
            assert_eq!(horizontal.pixel_at(x,y),if y==0 || y==3 {bg} else {expected[x as usize]});
            assert_eq!(vertical.pixel_at(x,y),if x==0 || x==3 {bg} else {expected[y as usize]});
        }}
        // Exercise fractional centered crops in both orientations.
        let colors=[[0,0,0,255],[40,80,20,255],[80,160,40,255],[120,240,60,255]];
        let horizontal=bilinear(3,2,frame("s",4,1,&colors),FitMode::Cover);
        let vertical=bilinear(2,3,frame("s",1,4,&colors),FitMode::Cover);
        // Visible source span is 1.5, centered at 2: centers 1.0,1.5,2.0.
        for i in 0..3 {
            let expected=[40+i as u8*20,80+i as u8*40,20+i as u8*10,255];
            for j in 0..2 {assert_eq!(horizontal.pixel_at(i,j),expected);assert_eq!(vertical.pixel_at(j,i),expected);}
        }
    }
    #[test]
    fn bilinear_q8_rounding_and_large_axis_bounds() {
        let axis=SampleAxis {origin_numerator:0,span:2,denominator:6,limit:2};
        assert_eq!(axis.bilinear(0),(0,1,0));
        assert_eq!(axis.bilinear(1),(0,1,128));
        assert_eq!(axis.bilinear(2),(1,1,0));
        let axis=SampleAxis {origin_numerator:0,span:7680,denominator:8640,limit:7680};
        assert!(axis.bilinear(4319).1<7680);
        let canvas=bilinear(3,1,frame("s",2,1,&[RED,BLUE]),FitMode::Stretch);
        assert_eq!(canvas.pixel_at(1,0),[128,0,128,255]);
    }
    #[test]
    fn exact_rgb_byte_orders_alpha_and_padded_stride() {
        for format in [PixelFormat::Bgra8,PixelFormat::Rgba8,PixelFormat::Abgr8,PixelFormat::Argb8] {
            let bytes=match format {
                PixelFormat::Bgra8|PixelFormat::Argb8=>vec![0,0,255,7,0,255,0,8,255,0,0,9,99,99,99,99],
                PixelFormat::Rgba8|PixelFormat::Abgr8=>vec![255,0,0,7,0,255,0,8,0,0,255,9,99,99,99,99],
                _=>unreachable!(),
            };
            let mut f=frame("s",3,1,&[]);let f_mut=Arc::get_mut(&mut f).unwrap();f_mut.bytes=bytes;f_mut.stride=16;f_mut.format=format;
            let canvas=single(3,1,f,FitMode::Stretch);
            assert_eq!(canvas.pixel_at(0,0),RED,"{format:?}");assert_eq!(canvas.pixel_at(1,0),GREEN,"{format:?}");assert_eq!(canvas.pixel_at(2,0),BLUE,"{format:?}");
            assert_eq!(format.min_buffer_len(3,1,16),Ok(16));assert_eq!(format.min_buffer_len(3,1,11),Err(FrameError::InvalidStride));
        }
        assert_eq!(pixel_to_bgra(PixelFormat::Nv12,[0;4]),Err(CompositorError::UnsupportedPixelFormat(PixelFormat::Nv12)));
    }
    #[test]
    fn stretch_nearest_neighbor_and_unchanged_state() {
        let f=frame("s",2,1,&[RED,BLUE]);let canvas=single(4,2,f.clone(),FitMode::Stretch);
        for y in 0..2 {for x in 0..4 {assert_eq!(canvas.pixel_at(x,y),if x<2 {RED} else {BLUE});}}
        let unchanged=Compositor::compose_single(4,2,"s",&ConsumerFrameState::Unchanged {frame:f},FitMode::Stretch,&CompositorConfig::default()).unwrap();
        assert_eq!(unchanged.canvas,canvas);assert_eq!(unchanged.regions[0].1,RegionRenderStatus::Rendered {source_id:"s".into(),frame_seq:42});
    }
    #[test]
    fn contain_letterbox_and_pillarbox_exact_coordinates() {
        let bg=CompositorConfig::default().background_bgra;
        let horizontal=single(4,4,frame("s",2,1,&[RED,BLUE]),FitMode::Contain);
        for y in 0..4 {for x in 0..4 {assert_eq!(horizontal.pixel_at(x,y),if y==0 || y==3 {bg} else if x<2 {RED} else {BLUE});}}
        let vertical=single(4,4,frame("s",1,2,&[RED,BLUE]),FitMode::Contain);
        for y in 0..4 {for x in 0..4 {assert_eq!(vertical.pixel_at(x,y),if x==0 || x==3 {bg} else if y<2 {RED} else {BLUE});}}
    }
    #[test]
    fn cover_center_crop_horizontal_and_vertical() {
        let horizontal=single(2,2,frame("s",4,2,&[BLUE,RED,GREEN,BLUE,BLUE,RED,GREEN,BLUE]),FitMode::Cover);
        for y in 0..2 {assert_eq!(horizontal.pixel_at(0,y),RED);assert_eq!(horizontal.pixel_at(1,y),GREEN);}
        let vertical=single(2,2,frame("s",2,4,&[BLUE,BLUE,RED,RED,GREEN,GREEN,BLUE,BLUE]),FitMode::Cover);
        for x in 0..2 {assert_eq!(vertical.pixel_at(x,0),RED);assert_eq!(vertical.pixel_at(x,1),GREEN);}
    }
    fn region(id:&str,source:&str,rect:NormalizedRect,z:i32)->LayoutRegion {
        LayoutRegion {region_id:id.into(),source_id:source.into(),rect,z_order:z,fit:FitMode::Stretch}
    }
    #[test]
    fn z_order_overlap_source_reuse_and_tie_order() {
        let layout=LayoutSpec {name:"layers".into(),regions:vec![
            region("overlay","blue",NormalizedRect::new(0.25,0.25,0.5,0.5).unwrap(),10),
            region("background","red",NormalizedRect::new(0.0,0.0,1.0,1.0).unwrap(),-1),
            region("reused","blue",NormalizedRect::new(0.0,0.0,0.25,0.25).unwrap(),11),
        ]};
        let sources=BTreeMap::from([("red".into(),state(frame("red",1,1,&[RED]))),("blue".into(),state(frame("blue",1,1,&[BLUE])))]);
        let report=Compositor::compose_layout(4,4,&layout,17,&sources,&CompositorConfig::default()).unwrap();
        assert_eq!(report.layout_revision,17);assert_eq!(report.regions.iter().map(|r|r.0.as_str()).collect::<Vec<_>>(),["background","overlay","reused"]);
        for y in 0..4 {for x in 0..4 {assert_eq!(report.canvas.pixel_at(x,y),if (x==0 && y==0) || ((1..3).contains(&x) && (1..3).contains(&y)) {BLUE} else {RED});}}
        let tied=LayoutSpec {name:"tied".into(),regions:vec![region("z","blue",NormalizedRect::new(0.0,0.0,1.0,1.0).unwrap(),0),region("a","red",NormalizedRect::new(0.0,0.0,1.0,1.0).unwrap(),0)]};
        assert_eq!(Compositor::compose_layout(1,1,&tied,0,&sources,&CompositorConfig::default()).unwrap().canvas.pixel_at(0,0),BLUE);
    }
    #[test]
    fn waiting_stale_and_unsupported_placeholders_are_explicit() {
        let config=CompositorConfig::default();let live=frame("s",1,1,&[GREEN]);
        let waiting=Compositor::compose_single(5,5,"s",&ConsumerFrameState::Waiting,FitMode::Stretch,&config).unwrap();
        assert_eq!(waiting.canvas.pixel_at(2,2),config.waiting_bgra);assert_ne!(waiting.canvas.pixel_at(0,0),config.waiting_bgra);
        assert_eq!(waiting.regions[0].1,RegionRenderStatus::Waiting {source_id:"s".into()});
        let stale=Compositor::compose_single(5,5,"s",&ConsumerFrameState::Stale {frame_seq:42,age_ms:2345,last_frame:live},FitMode::Cover,&config).unwrap();
        assert_eq!(stale.canvas.pixel_at(2,2),config.stale_bgra);assert_ne!(stale.canvas.pixel_at(0,0),config.stale_bgra);assert_ne!(waiting.canvas,stale.canvas);
        assert!(!stale.canvas.bgra.chunks_exact(4).any(|p|p==GREEN));
        assert_eq!(stale.regions[0].1,RegionRenderStatus::Stale {source_id:"s".into(),frame_seq:42,age_ms:2345});
        let mut nv12=frame("s",2,2,&[]);let f=Arc::get_mut(&mut nv12).unwrap();f.format=PixelFormat::Nv12;f.stride=2;f.bytes=vec![0;6];
        let unsupported=Compositor::compose_single(5,5,"s",&state(nv12),FitMode::Stretch,&config).unwrap();
        assert_eq!(unsupported.canvas.pixel_at(2,2),config.stale_bgra);
        assert_eq!(unsupported.regions[0].1,RegionRenderStatus::UnsupportedFormat {source_id:"s".into(),format:PixelFormat::Nv12});
        let missing=Compositor::compose_layout(5,5,&LayoutSpec::single("s").unwrap(),0,&BTreeMap::new(),&config).unwrap();
        assert_eq!(missing,waiting);
    }
    #[test]
    fn bmp_top_down_32bit_header_and_exact_payload() {
        let canvas=single(2,2,frame("s",2,2,&[RED,BLUE,GREEN,RED]),FitMode::Stretch);let bmp=encode_bmp_bgra(&canvas);
        fn u32_at(bytes:&[u8],offset:usize)->u32 {u32::from_le_bytes(bytes[offset..offset+4].try_into().unwrap())}
        assert_eq!(&bmp[..2],b"BM");assert_eq!(bmp.len(),54+16);assert_eq!(u32_at(&bmp,2),bmp.len() as u32);
        assert_eq!(u32_at(&bmp,10),54);assert_eq!(u32_at(&bmp,14),40);assert_eq!(u32_at(&bmp,18),2);
        assert_eq!(i32::from_le_bytes(bmp[22..26].try_into().unwrap()),-2);
        assert_eq!(&bmp[26..28],&1u16.to_le_bytes());assert_eq!(&bmp[28..30],&32u16.to_le_bytes());
        assert_eq!(u32_at(&bmp,30),0);assert_eq!(u32_at(&bmp,34),16);assert_eq!(&bmp[54..],&canvas.bgra);
        // Odd widths still need no padding in 32-bit BMPs.
        let odd=single(3,1,frame("s",3,1,&[RED,GREEN,BLUE]),FitMode::Stretch);assert_eq!(encode_bmp_bgra(&odd).len(),66);
    }
    #[test]
    fn validation_clipping_and_tiny_regions() {
        let config=CompositorConfig::default();let layout=LayoutSpec::single("s").unwrap();
        for (w,h) in [(0,1),(1,0),(7681,1),(1,4321),(u32::MAX,u32::MAX)] {
            assert_eq!(Compositor::compose_layout(w,h,&layout,0,&BTreeMap::new(),&config),Err(CompositorError::InvalidCanvasDimensions));
        }
        let mut invalid=layout.clone();invalid.regions[0].rect.w=f64::NAN;
        assert_eq!(Compositor::compose_layout(1,1,&invalid,0,&BTreeMap::new(),&config),Err(CompositorError::InvalidLayout(LayoutError::InvalidRect)));
        let mut broken=frame("s",1,1,&[]);
        assert_eq!(Compositor::compose_single(1,1,"s",&state(broken.clone()),FitMode::Stretch,&config),Err(CompositorError::InvalidFrame(FrameError::BufferTooSmall)));
        Arc::get_mut(&mut broken).unwrap().stride=1;
        assert_eq!(Compositor::compose_single(1,1,"s",&state(broken),FitMode::Stretch,&config),Err(CompositorError::InvalidFrame(FrameError::InvalidStride)));
        assert!(matches!(Compositor::compose_single(1,1,"other",&state(frame("s",1,1,&[RED])),FitMode::Stretch,&config),Err(CompositorError::SourceMismatch {..})));
        let mut tiny=layout.clone();tiny.regions[0].rect=NormalizedRect::new(0.0,0.0,0.001,0.001).unwrap();
        let report=Compositor::compose_layout(1,1,&tiny,0,&BTreeMap::new(),&config).unwrap();assert_eq!(report.canvas.pixel_at(0,0),config.background_bgra);
        let mut epsilon=layout;epsilon.regions[0].rect.w+=0.5e-9;
        assert!(Compositor::compose_layout(1,1,&epsilon,0,&BTreeMap::new(),&config).is_ok());
        assert!(encode_bmp_bgra(&CanvasBuffer {width:1,height:1,bgra:vec![]}).is_empty());
    }
    #[test]
    fn fast_paths_match_same_size_and_half_size_for_bgra_and_rgba() {
        // 1x same-size BGRA forces alpha=255; RGBA swaps R/B and forces alpha=255.
        let bgra_in=frame("b",2,2,&[[10,20,30,0],[40,50,60,128],[70,80,90,1],[100,110,120,255]]);
        let bgra_out=bilinear(2,2,bgra_in,FitMode::Contain);
        assert_eq!(bgra_out.pixel_at(0,0),[10,20,30,255]);
        assert_eq!(bgra_out.pixel_at(1,1),[100,110,120,255]);

        let rgba_in=Arc::new(VideoFrameBuffer {
            source_id:"r".into(),remote_display:0,frame_seq:1,width:2,height:2,stride:8,
            format:PixelFormat::Rgba8,received_at:Instant::now(),
            bytes:vec![30,20,10,0, 60,50,40,128, 90,80,70,1, 120,110,100,255],
        });
        let rgba_out=bilinear(2,2,rgba_in,FitMode::Contain);
        assert_eq!(rgba_out.bgra,bgra_out.bgra);

        // 2x half-size bilinear average (matches (p0+p1+p2+p3+2)/4 with R/B swap for RGBA).
        let bgra_4x2=frame("b2",4,2,&[
            [0,10,20,0],[4,14,24,0],[100,200,50,0],[102,202,52,0],
            [2,12,22,0],[6,16,26,0],[100,200,50,0],[102,202,52,0],
        ]);
        let half_b=bilinear(2,1,bgra_4x2,FitMode::Contain);
        assert_eq!(half_b.pixel_at(0,0),[3,13,23,255]);
        assert_eq!(half_b.pixel_at(1,0),[101,201,51,255]);

        let rgba_4x2=Arc::new(VideoFrameBuffer {
            source_id:"r2".into(),remote_display:0,frame_seq:2,width:4,height:2,stride:16,
            format:PixelFormat::Rgba8,received_at:Instant::now(),
            bytes:vec![
                20,10,0,0, 24,14,4,0, 50,200,100,0, 52,202,102,0,
                22,12,2,0, 26,16,6,0, 50,200,100,0, 52,202,102,0,
            ],
        });
        let half_r=bilinear(2,1,rgba_4x2,FitMode::Contain);
        assert_eq!(half_r.bgra,half_b.bgra);
    }
}

// Interpolate premultiplied channels and alpha independently in Q8 coordinates.
fn render_overlay(canvas:&mut CanvasBuffer,rect:Rect,o:&RegionOverlay)->Result<(),CompositorError> {
    o.bitmap.validate()?;
    let b=&o.bitmap;
    let mut w=((rect.w as u64*o.width_permille.clamp(50,1000) as u64+500)/1000).max(1).min(rect.w as u64) as u32;
    let mut h=((w as u64*b.height as u64+b.width as u64/2)/b.width as u64).max(1) as u32;
    let max_h=rect.h.max(1);
    if h>max_h {h=max_h;w=((h as u64*b.width as u64+b.height as u64/2)/b.height as u64).max(1).min(w as u64).min(rect.w as u64) as u32;}
    let dx=rect.x+(((rect.w-w) as u64*o.x_permille.min(1000) as u64+500)/1000) as u32;
    let dy=rect.y+(((rect.h-h) as u64*o.y_permille.min(1000) as u64+500)/1000) as u32;
    let ax=SampleAxis{origin_numerator:0,span:b.width as u64,denominator:2*w as u64,limit:b.width as u64};
    let ay=SampleAxis{origin_numerator:0,span:b.height as u64,denominator:2*h as u64,limit:b.height as u64};
    for y in 0..h {let (y0,y1,wy)=ay.bilinear(y);
        for x in 0..w {let (x0,x1,wx)=ax.bilinear(x);
            let weights=[(256-wx)*(256-wy),wx*(256-wy),(256-wx)*wy,wx*wy];
            let offsets=[(y0*b.width as usize+x0)*4,(y0*b.width as usize+x1)*4,(y1*b.width as usize+x0)*4,(y1*b.width as usize+x1)*4];
            let alpha:u64=offsets.iter().zip(weights).map(|(&i,v)|b.bgra[i+3] as u64*v as u64).sum();
            let opacity=o.opacity.clamp(51,255) as u64;
            let eff=(alpha*opacity+32768*255)/(65536*255);
            if eff==0 {continue;}
            let dst=((dy+y) as usize*canvas.width as usize+(dx+x) as usize)*4;
            for c in 0..3 {
                let premul:u64=offsets.iter().zip(weights).map(|(&i,v)|b.bgra[i+c] as u64*b.bgra[i+3] as u64*v as u64).sum();
                let color=(premul+alpha/2)/alpha;
                canvas.bgra[dst+c]=((color*eff+canvas.bgra[dst+c] as u64*(255-eff)+127)/255) as u8;
            }
            canvas.bgra[dst+3]=255;
        }
    }
    Ok(())
}

#[cfg(test)]
mod overlay_tests {
    use super::*;
    fn overlay(pixel:[u8;4])->RegionOverlay {RegionOverlay{bitmap:Arc::new(OverlayBitmap::new(1,1,pixel.to_vec()).unwrap()),x_permille:0,y_permille:0,width_permille:250,opacity:255}}
    #[test]
    fn positions_corners_center_and_tiny_bounds() {
        for (rw,rh) in [(20,12),(2,2),(1,1)] {
            for x in [0,500,1000] {for y in [0,500,1000] {
                let mut c=CanvasBuffer{width:rw+4,height:rh+4,bgra:vec![0;((rw+4)*(rh+4)*4) as usize]};
                let mut o=overlay([9,87,201,255]);o.x_permille=x;o.y_permille=y;
                render_overlay(&mut c,Rect{x:2,y:2,w:rw,h:rh},&o).unwrap();
                let w=((rw*250+500)/1000).max(1);let h=w.min(rh.max(1));let w=w.min(h);
                let dx=2+((rw-w)*x as u32+500)/1000;let dy=2+((rh-h)*y as u32+500)/1000;
                assert_eq!(c.pixel_at(dx,dy),[9,87,201,255]);
                for yy in 0..c.height {for xx in 0..c.width {if xx<2||xx>=2+rw||yy<2||yy>=2+rh {assert_eq!(c.pixel_at(xx,yy),[0;4]);}}}
            }}
        }
    }
    #[test]
    fn blend_scaling_and_premultiplied_transparent_edges() {
        for transparent in [[0,0,0,0],[255,255,255,0]] {
            let mut o=overlay([0,0,255,255]);o.width_permille=500;
            o.bitmap=Arc::new(OverlayBitmap::new(2,1,[transparent,[0,0,255,255]].concat()).unwrap());
            let mut c=CanvasBuffer{width:8,height:8,bgra:[0,0,255,255].repeat(64)};
            render_overlay(&mut c,Rect{x:0,y:0,w:8,h:8},&o).unwrap();
            assert!(c.bgra.chunks_exact(4).all(|p|p==[0,0,255,255]),"no dark/white fringes over red");
        }
        for opacity in [51,128,255] {for alpha in [0,128,255] {
            let mut o=overlay([200,100,50,alpha]);o.opacity=opacity;
            let mut c=CanvasBuffer{width:8,height:8,bgra:[20,40,60,255].repeat(64)};
            render_overlay(&mut c,Rect{x:0,y:0,w:8,h:8},&o).unwrap();
            let a=(alpha as u32*opacity as u32+127)/255;
            let expected=[(200*a+20*(255-a)+127)/255,(100*a+40*(255-a)+127)/255,(50*a+60*(255-a)+127)/255,255];
            assert_eq!(c.pixel_at(0,0),expected.map(|n|n as u8));
        }}
    }
    #[test]
    fn empty_map_compatibility_and_placeholder_overlays() {
        let spec=LayoutSpec::single("s").unwrap();let config=CompositorConfig::default();
        let frame=Arc::new(VideoFrameBuffer{source_id:"s".into(),frame_seq:1,width:1,height:1,stride:4,format:PixelFormat::Bgra8,bytes:vec![1,2,3,255],remote_display:0,received_at:std::time::Instant::now()});
        let unsupported=Arc::new(VideoFrameBuffer{source_id:"s".into(),remote_display:0,frame_seq:2,width:2,height:2,stride:2,format:PixelFormat::Nv12,received_at:std::time::Instant::now(),bytes:vec![0;6]});
        for state in [ConsumerFrameState::Waiting,ConsumerFrameState::Stale{frame_seq:1,age_ms:999,last_frame:frame.clone()},ConsumerFrameState::Unchanged{frame},ConsumerFrameState::Unchanged{frame:unsupported}] {
            let sources=BTreeMap::from([("s".into(),state)]);
            let old=Compositor::compose_layout(20,12,&spec,17,&sources,&config).unwrap();
            assert_eq!(old,Compositor::compose_layout_with_overlays(20,12,&spec,17,&sources,&config,&BTreeMap::new()).unwrap());
            let map=BTreeMap::from([("s".into(),overlay([9,87,201,255]))]);
            let c=Compositor::compose_layout_with_overlays(20,12,&spec,17,&sources,&config,&map).unwrap().canvas;
            assert_eq!(c.pixel_at(0,0),[9,87,201,255]);
        }
    }
    #[test]
    fn fullscreen_transparent_overlay_and_vertical_labels_stay_in_bounds() {
        let mut o=overlay([200,100,50,128]);o.width_permille=1000;
        let mut c=CanvasBuffer{width:16,height:16,bgra:[20,40,60,255].repeat(256)};
        render_overlay(&mut c,Rect{x:0,y:0,w:16,h:16},&o).unwrap();
        // A square bitmap covers the whole square region, including all four edges.
        assert!(c.bgra.chunks_exact(4).all(|p|p==[110,70,55,255]));
        o.bitmap=Arc::new(OverlayBitmap::new(100,600,[9,87,201,255].repeat(60000)).unwrap());
        for (rw,rh,expected_w) in [(100,600,100),(20,12,2),(2,2,1),(1,1,1)] {
            for x in [0,500,1000] {for y in [0,500,1000] {
                o.x_permille=x;o.y_permille=y;
                let mut c=CanvasBuffer{width:rw+4,height:rh+4,bgra:[0,0,0,255].repeat(((rw+4)*(rh+4)) as usize)};
                render_overlay(&mut c,Rect{x:2,y:2,w:rw,h:rh},&o).unwrap();
                let changed=c.bgra.chunks_exact(4).filter(|p|*p==[9,87,201,255]).count();
                assert_eq!(changed,(expected_w*rh) as usize);
                for yy in 0..c.height {for xx in 0..c.width {if xx<2||xx>=2+rw||yy<2||yy>=2+rh {assert_eq!(c.pixel_at(xx,yy),[0,0,0,255]);}}}
            }}
        }
        assert!(OverlayBitmap::new(100,640,vec![0;256000]).is_ok());
        assert!(OverlayBitmap::new(110,600,vec![0;264000]).is_err());
    }
    #[test]
    fn bitmap_rejects_bad_sizes_and_lengths() {
        for (w,h) in [(0,1),(1,0),(641,1),(1,641),(640,640)] {assert!(OverlayBitmap::new(w,h,vec![]).is_err());}
        assert!(OverlayBitmap::new(1,1,vec![0;3]).is_err());
        assert!(OverlayBitmap::new(640,100,vec![0;256000]).is_ok());
    }
}
