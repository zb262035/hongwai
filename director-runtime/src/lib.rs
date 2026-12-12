//! Windows runtime boundary for the portable director core.
pub mod auth;
#[cfg(windows)]
pub mod local_window;
#[cfg(windows)]
pub mod credential_vault;
#[cfg(windows)]
pub mod d3d11_presenter;
#[cfg(windows)]
pub mod output_window;
#[cfg(windows)]
pub mod output_controller;
pub mod transport;
#[cfg(windows)]
pub mod session_pool;
#[cfg(windows)]
pub mod domain_api;
#[cfg(windows)]
pub use d3d11_presenter::*;

#[cfg(windows)]
pub mod rustdesk_backend;

pub mod deck_server;
#[cfg(windows)]
pub mod presentation;

#[cfg(windows)]
pub mod com_worker;
pub mod overlay_store;

#[cfg(windows)]
pub mod lan_cast_backend;
#[cfg(windows)]
pub mod lan_cast_ingress;
#[cfg(windows)]
pub mod hotkey_devices;
#[cfg(windows)]
pub mod hotkey_ingress;
