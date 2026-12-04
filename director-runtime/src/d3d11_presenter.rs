//! CPU-composed BGRA8 -> mapped upload texture -> DXGI swap chain, without HLSL.
//! CPU composition and optional CPU scaling still cost CPU time. GPU multi-region
//! shader composition and NV12 plane presentation belong to optional milestone B4.
//! All interfaces use generated windows 0.51.1 bindings; no COM vtables are authored here.
use crate::output_window::{dimensions, validate_canvas, WindowError, WindowPresenter};
use hongwai_director::CanvasBuffer;
use std::marker::PhantomData;
use std::rc::Rc;
use windows::core::{ComInterface, HRESULT};
use windows::Win32::Foundation::{BOOL, DXGI_STATUS_OCCLUDED, HMODULE, HWND};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP};
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::Win32::Graphics::Dxgi::*;

/// Strictly !Send/!Sync, including the immediate context and swap chain.
pub struct D3D11BgraPresenter {
    // Drop implementation clears bindings; upload and swap chain drop before device.
    upload: Option<ID3D11Texture2D>,
    swap_chain: IDXGISwapChain,
    context: ID3D11DeviceContext,
    device: ID3D11Device,
    width: u32,
    height: u32,
    adapter_name: String,
    driver_name: &'static str,
    _owner: PhantomData<Rc<()>>,
}
fn dxgi_error(e: windows::core::Error) -> WindowError {
    classify_hresult(e.code())
        .err()
        .unwrap_or(WindowError::Windows(e.code().0))
}
fn classify_hresult(hr: HRESULT) -> Result<(), WindowError> {
    if hr == DXGI_ERROR_DEVICE_REMOVED || hr == DXGI_ERROR_DEVICE_RESET {
        Err(WindowError::DeviceLost)
    } else if hr == DXGI_STATUS_OCCLUDED || hr.is_ok() {
        Ok(())
    } else {
        Err(WindowError::Windows(hr.0))
    }
}
impl D3D11BgraPresenter {
    /// Create a hardware D3D11 presenter; failure is returned without silent WARP.
    ///
    /// # Safety
    /// hwnd must be live, owned by this thread, and outlive this presenter.
    pub unsafe fn new(hwnd: HWND, width: u32, height: u32) -> Result<Self, WindowError> {
        Self::create(hwnd, width, height, false)
    }
    /// Explicit WARP selection for environments without suitable hardware.
    ///
    /// # Safety
    /// Same window lifetime/thread requirements as `new`.
    pub unsafe fn new_warp(hwnd: HWND, width: u32, height: u32) -> Result<Self, WindowError> {
        Self::create(hwnd, width, height, true)
    }
    unsafe fn create(hwnd: HWND, width: u32, height: u32, warp: bool) -> Result<Self, WindowError> {
        dimensions(width, height)?;
        if hwnd.0 == 0 {
            return Err(WindowError::Closed);
        }
        let desc = DXGI_SWAP_CHAIN_DESC {
            BufferDesc: DXGI_MODE_DESC {
                Width: width,
                Height: height,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                ..Default::default()
            },
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            BufferUsage: DXGI_USAGE_RENDER_TARGET_OUTPUT,
            BufferCount: 2,
            OutputWindow: hwnd,
            Windowed: BOOL(1),
            SwapEffect: DXGI_SWAP_EFFECT_DISCARD,
            Flags: 0,
        };
        let (mut device, mut context, mut swap_chain) = (None, None, None);
        // SAFETY: validated HWND and live out parameters; generated bindings own
        // returned COM references. No debug layer or shader compiler is required.
        D3D11CreateDeviceAndSwapChain(
            None,
            if warp {
                D3D_DRIVER_TYPE_WARP
            } else {
                D3D_DRIVER_TYPE_HARDWARE
            },
            HMODULE(0),
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            D3D11_SDK_VERSION,
            Some(&desc),
            Some(&mut swap_chain),
            Some(&mut device),
            None,
            Some(&mut context),
        )
        .map_err(dxgi_error)?;
        let device: ID3D11Device = device.ok_or(WindowError::GraphicsUnavailable)?;
        let context = context.ok_or(WindowError::GraphicsUnavailable)?;
        let swap_chain = swap_chain.ok_or(WindowError::GraphicsUnavailable)?;
        let mut adapter_desc = DXGI_ADAPTER_DESC::default();
        device
            .cast::<IDXGIDevice>()
            .map_err(dxgi_error)?
            .GetAdapter()
            .map_err(dxgi_error)?
            .GetDesc(&mut adapter_desc)
            .map_err(dxgi_error)?;
        let adapter_name = String::from_utf16_lossy(
            &adapter_desc.Description[..adapter_desc
                .Description
                .iter()
                .position(|c| *c == 0)
                .unwrap_or(adapter_desc.Description.len())],
        );
        let mut presenter = Self {
            upload: None,
            swap_chain,
            context,
            device,
            width,
            height,
            adapter_name,
            driver_name: if warp { "warp" } else { "hardware" },
            _owner: PhantomData,
        };
        presenter.create_upload()?;
        Ok(presenter)
    }
    pub fn adapter_name(&self) -> &str {
        &self.adapter_name
    }
    pub fn driver_name(&self) -> &'static str {
        self.driver_name
    }
    fn create_upload(&mut self) -> Result<(), WindowError> {
        let desc = D3D11_TEXTURE2D_DESC {
            Width: self.width,
            Height: self.height,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_STAGING,
            BindFlags: 0,
            CPUAccessFlags: D3D11_CPU_ACCESS_WRITE.0 as u32,
            MiscFlags: 0,
        };
        let mut texture = None;
        // SAFETY: valid descriptor and output storage; this texture has no views
        // or pipeline bindings, and is never a swap-chain back-buffer reference.
        unsafe { self.device.CreateTexture2D(&desc, None, Some(&mut texture)) }
            .map_err(dxgi_error)?;
        self.upload = Some(texture.ok_or(WindowError::GraphicsUnavailable)?);
        Ok(())
    }
}
impl WindowPresenter for D3D11BgraPresenter {
    fn backend_name(&self) -> &'static str {
        "d3d11-bgra"
    }
    fn adapter_name(&self) -> Option<String> {
        Some(format!("{} ({})", self.adapter_name, self.driver_name))
    }
    fn resize(&mut self, width: u32, height: u32) -> Result<(), WindowError> {
        dimensions(width, height)?;
        // CRITICAL: there are no stored back-buffer references or RTVs. Every
        // GetBuffer reference is local to present_bgra and is dropped on return.
        // Release upload, clear indirect bindings and flush before ResizeBuffers.
        self.upload = None;
        unsafe {
            self.context.ClearState();
            self.context.Flush();
            self.swap_chain
                .ResizeBuffers(2, width, height, DXGI_FORMAT_B8G8R8A8_UNORM, 0)
        }
        .map_err(dxgi_error)?;
        self.width = width;
        self.height = height;
        self.create_upload()
    }
    fn present_bgra(&mut self, canvas: &CanvasBuffer) -> Result<(), WindowError> {
        validate_canvas(canvas)?;
        let upload = self
            .upload
            .as_ref()
            .ok_or(WindowError::GraphicsUnavailable)?;
        // SAFETY: no outstanding mappings; all operations occur on owning thread.
        unsafe {
            let back: ID3D11Texture2D = self.swap_chain.GetBuffer(0).map_err(dxgi_error)?;
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(upload, 0, D3D11_MAP_WRITE, 0, Some(&mut mapped))
                .map_err(dxgi_error)?;
            let result = write_rows(canvas, self.width, self.height, &mapped);
            self.context.Unmap(upload, 0); // unconditional, including validation errors
            result?;
            self.context.CopyResource(&back, upload);
            classify_hresult(self.swap_chain.Present(0, 0))
        }
    }
}
impl Drop for D3D11BgraPresenter {
    fn drop(&mut self) {
        unsafe {
            self.context.ClearState();
            self.context.Flush();
        }
    }
}
/// Mapped destination dimensions are the swap-chain dimensions. Copy identical
/// sizes row-by-row; otherwise deterministic pixel-center nearest-neighbor scale.
unsafe fn write_rows(
    canvas: &CanvasBuffer,
    w: u32,
    h: u32,
    mapped: &D3D11_MAPPED_SUBRESOURCE,
) -> Result<(), WindowError> {
    let row_bytes = w as usize * 4;
    if mapped.pData.is_null() || (mapped.RowPitch as usize) < row_bytes {
        return Err(WindowError::GraphicsUnavailable);
    }
    for y in 0..h {
        let row = std::slice::from_raw_parts_mut(
            (mapped.pData as *mut u8).add(y as usize * mapped.RowPitch as usize),
            row_bytes,
        );
        let sy = ((2 * y as u64 + 1) * canvas.height as u64 / (2 * h as u64)) as usize;
        if w == canvas.width && h == canvas.height {
            row.copy_from_slice(&canvas.bgra[sy * row_bytes..(sy + 1) * row_bytes]);
        } else {
            for x in 0..w {
                let sx = ((2 * x as u64 + 1) * canvas.width as u64 / (2 * w as u64)) as usize;
                let offset = (sy * canvas.width as usize + sx) * 4;
                row[x as usize * 4..x as usize * 4 + 4]
                    .copy_from_slice(&canvas.bgra[offset..offset + 4]);
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn hresult_device_loss_occlusion_and_other_failures() {
        assert_eq!(
            classify_hresult(DXGI_ERROR_DEVICE_REMOVED),
            Err(WindowError::DeviceLost)
        );
        assert_eq!(
            classify_hresult(DXGI_ERROR_DEVICE_RESET),
            Err(WindowError::DeviceLost)
        );
        assert_eq!(classify_hresult(DXGI_STATUS_OCCLUDED), Ok(()));
        assert_eq!(classify_hresult(HRESULT(0)), Ok(()));
        assert_eq!(classify_hresult(HRESULT(-1)), Err(WindowError::Windows(-1)));
    }
    #[test]
    fn upload_row_pitch_and_scaling_are_exact() {
        let canvas = CanvasBuffer {
            width: 2,
            height: 1,
            bgra: vec![0, 0, 255, 255, 255, 0, 0, 255],
        };
        let mut memory = vec![99u8; 48];
        let mapped = D3D11_MAPPED_SUBRESOURCE {
            pData: memory.as_mut_ptr().cast(),
            RowPitch: 24,
            DepthPitch: 48,
        };
        unsafe { write_rows(&canvas, 4, 2, &mapped) }.unwrap();
        for y in 0..2 {
            assert_eq!(
                &memory[y * 24..y * 24 + 16],
                &[0, 0, 255, 255, 0, 0, 255, 255, 255, 0, 0, 255, 255, 0, 0, 255]
            );
            assert_eq!(&memory[y * 24 + 16..(y + 1) * 24], &[99; 8]);
        }
        let mut exact = vec![99u8; 12];
        let mapped = D3D11_MAPPED_SUBRESOURCE {
            pData: exact.as_mut_ptr().cast(),
            RowPitch: 12,
            DepthPitch: 12,
        };
        unsafe { write_rows(&canvas, 2, 1, &mapped) }.unwrap();
        assert_eq!(&exact[..8], &canvas.bgra);
        assert_eq!(&exact[8..], &[99; 4]);
    }
}
