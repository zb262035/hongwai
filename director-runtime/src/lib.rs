//! Windows runtime boundary for the portable director core.
#[cfg(windows)]
pub mod credential_vault;
#[cfg(windows)]
pub mod d3d11_presenter;
#[cfg(windows)]
pub mod output_window;
#[cfg(windows)]
pub use d3d11_presenter::*;
