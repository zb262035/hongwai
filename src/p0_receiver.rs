use crate::client::Data;
use base::message_proto::message::Union;

pub fn fixed_option(name: &str) -> Option<bool> {
    match name {
        "view-only" | "disable-clipboard" | "disable-audio" => Some(true),
        "enable-file-copy-paste"
        | "lock-after-session-end"
        | "privacy-mode"
        | "block-input"
        | "unblock-input" => Some(false),
        _ => None,
    }
}

pub fn allows_outbound(data: &Data) -> bool {
    match data {
        Data::Message(message) => !matches!(
            message.union.as_ref(),
            Some(Union::MouseEvent(_))
                | Some(Union::KeyEvent(_))
                | Some(Union::PointerDeviceEvent(_))
                | Some(Union::Clipboard(_))
                | Some(Union::MultiClipboards(_))
                | Some(Union::Cliprdr(_))
                | Some(Union::FileAction(_))
                | Some(Union::FileResponse(_))
                | Some(Union::TerminalAction(_))
                | Some(Union::TerminalResponse(_))
                | Some(Union::PortForwardChannel(_))
                | Some(Union::OsLogin(_))
        ),
        #[cfg(not(any(target_os = "android", target_os = "ios")))]
        Data::InitialClipboard(..) => false,
        Data::SendFiles(..)
        | Data::RemoveDirAll(..)
        | Data::ConfirmDeleteFiles(..)
        | Data::SetNoConfirm(..)
        | Data::RemoveDir(..)
        | Data::RemoveFile(..)
        | Data::CreateDir(..)
        | Data::AddPortForward(..)
        | Data::NewRDP
        | Data::SetConfirmOverrideFile(..)
        | Data::AddJob(..)
        | Data::ResumeJob(..)
        | Data::ElevateDirect
        | Data::ElevateWithLogon(..)
        | Data::RenameFile(..)
        | Data::NewVoiceCall => false,
        _ => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use base::message_proto::{Clipboard, KeyEvent, Message, MouseEvent, TestDelay};

    #[test]
    fn receiver_options_are_view_only_without_clipboard_files_or_audio() {
        assert_eq!(fixed_option("view-only"), Some(true));
        assert_eq!(fixed_option("disable-clipboard"), Some(true));
        assert_eq!(fixed_option("enable-file-copy-paste"), Some(false));
        assert_eq!(fixed_option("disable-audio"), Some(true));
        assert_eq!(fixed_option("show-quality-monitor"), None);
    }

    #[test]
    fn receiver_drops_remote_input_and_clipboard() {
        for union in [
            Union::MouseEvent(MouseEvent::default()),
            Union::KeyEvent(KeyEvent::default()),
            Union::Clipboard(Clipboard::default()),
        ] {
            let message = Message {
                union: Some(union),
                ..Default::default()
            };
            assert!(!allows_outbound(&Data::Message(message)));
        }
        assert!(!allows_outbound(&Data::ElevateDirect));
        assert!(!allows_outbound(&Data::NewRDP));
    }

    #[test]
    fn receiver_keeps_connection_and_video_control_messages() {
        let message = Message {
            union: Some(Union::TestDelay(TestDelay::default())),
            ..Default::default()
        };
        assert!(allows_outbound(&Data::Message(message)));
        assert!(allows_outbound(&Data::Close));
        assert!(allows_outbound(&Data::ResetDecoder(None)));
    }
}
