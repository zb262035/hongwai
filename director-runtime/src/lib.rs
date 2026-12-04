//! Windows runtime boundary for the portable director core.
pub mod auth;
#[cfg(windows)]
pub mod credential_vault;
#[cfg(windows)]
pub mod d3d11_presenter;
#[cfg(windows)]
pub mod output_window;
pub mod transport;
#[cfg(windows)]
pub use d3d11_presenter::*;
