//! Fixed local custody commands; private inputs use a dedicated human-only pipe.
use serde_json::Value;
use std::sync::Mutex;
static BUSY: Mutex<()> = Mutex::new(());
#[derive(serde::Deserialize, serde::Serialize)]
#[serde(tag = "operation", rename_all = "lowercase", deny_unknown_fields)]
pub enum SetupInput {
    Read {},
    Prepare { budget: String, deposit: String },
    Approve { id: String, digest: String },
    Cancel { id: String, digest: String },
    Retry { id: String },
    Deposit { id: String, digest: String },
}

#[derive(serde::Deserialize, serde::Serialize)]
#[serde(
    tag = "operation",
    rename_all = "lowercase",
    rename_all_fields = "camelCase",
    deny_unknown_fields
)]
pub enum WalletInput {
    Create {
        chain_id: u64,
    },
    Import {
        chain_id: u64,
    },
    Backup {
        chain_id: u64,
        address: String,
    },
    Confirm {
        chain_id: u64,
        address: String,
    },
    Select {
        chain_id: u64,
        address: String,
        token: String,
    },
    Retry {
        chain_id: u64,
        address: String,
        token: String,
    },
    Status {},
}
impl WalletInput {
    fn private(&self) -> bool {
        matches!(
            self,
            Self::Create { .. } | Self::Import { .. } | Self::Backup { .. } | Self::Confirm { .. }
        )
    }
}

#[derive(serde::Deserialize, serde::Serialize)]
#[serde(
    tag = "operation",
    rename_all = "lowercase",
    rename_all_fields = "camelCase",
    deny_unknown_fields
)]
pub enum ManageInput {
    Refund {
        wallet: String,
        chain_id: u64,
        token: String,
        action: String,
        channel: String,
        id: Option<String>,
        digest: Option<String>,
    },
    AuditRetry {
        wallet: String,
        chain_id: u64,
        token: String,
    },
    History {
        wallet: String,
        chain_id: u64,
        token: String,
        kind: String,
        before: u64,
    },
    Claude {
        wallet: String,
        chain_id: u64,
        token: String,
    },
    Read {
        wallet: String,
        chain_id: u64,
        token: String,
    },
    Review {
        wallet: String,
        chain_id: u64,
        token: String,
        kind: String,
        id: String,
    },
    Decide {
        wallet: String,
        chain_id: u64,
        token: String,
        kind: String,
        id: String,
        digest: String,
        decision: String,
    },
    Channel {
        wallet: String,
        chain_id: u64,
        token: String,
        id: String,
        channel: String,
    },
}

#[derive(serde::Deserialize, serde::Serialize)]
#[serde(tag = "operation", rename_all = "lowercase", rename_all_fields = "camelCase", deny_unknown_fields)]
pub enum PrivateInput {
    Create { chain_id: u64 },
    Import { chain_id: u64, secret: String },
    Backup { chain_id: u64, address: String },
    Confirm { chain_id: u64, address: String },
}

pub enum Action {
    Private(PrivateInput),
    Manage(ManageInput),
    Snapshot,
    Refresh,
    Open,
    Setup(SetupInput),
    Wallet(WalletInput),
}
impl Action {
    fn argument(&self) -> &'static str {
        match self {
            Self::Private(_) => "native-wallet",
            Self::Manage(_) => "manage",
            Self::Snapshot => "snapshot",
            Self::Refresh => "refresh",
            Self::Open => "open-approvals",
            Self::Setup(_) => "setup",
            Self::Wallet(_) => "wallet",
        }
    }
}
const REFUSED: &str = "Protected custody is unavailable. Use the installed human desktop application. Check the original request status before retrying; the outcome may be pending.";
pub fn request(action: Action) -> Result<Value, String> {
    // Dev builds cannot contact custody even if compiled with the feature.
    if !cfg!(all(
        feature = "installed-custody",
        not(debug_assertions),
        target_os = "macos"
    )) {
        return Err("Live custody is disabled in this local preview.".into());
    }
    if matches!(&action, Action::Wallet(input) if input.private()) {
        return Err(REFUSED.to_string());
    }
    let _lock = BUSY
        .try_lock()
        .map_err(|_| "A desktop request is already in progress.".to_string())?;
    protected(action).map_err(|_| REFUSED.to_string())
}
#[cfg(target_os = "macos")]
fn root_owned(path: &std::path::Path) -> Result<(), ()> {
    use std::os::unix::{ffi::OsStrExt, fs::MetadataExt};
    unsafe extern "C" {
        fn acl_get_file(path: *const libc::c_char, kind: libc::c_int) -> *mut libc::c_void;
        fn acl_get_entry(
            acl: *mut libc::c_void,
            id: libc::c_int,
            entry: *mut *mut libc::c_void,
        ) -> libc::c_int;
        fn acl_free(acl: *mut libc::c_void) -> libc::c_int;
    }
    for item in path.ancestors() {
        let meta = item.symlink_metadata().map_err(|_| ())?;
        if meta.file_type().is_symlink() || meta.uid() != 0 || meta.mode() & 0o022 != 0 {
            return Err(());
        }
        let name = std::ffi::CString::new(item.as_os_str().as_bytes()).map_err(|_| ())?;
        unsafe {
            *libc::__error() = 0;
            let acl = acl_get_file(name.as_ptr(), 0x100);
            if acl.is_null() {
                if *libc::__error() != libc::ENOENT {
                    return Err(());
                }
            } else {
                let mut entry = std::ptr::null_mut();
                *libc::__error() = 0;
                let result = acl_get_entry(acl, 0, &mut entry);
                let error = *libc::__error();
                acl_free(acl);
                if result != -1 || error != libc::ENOENT {
                    return Err(());
                }
            }
        }
    }
    Ok(())
}
#[cfg(target_os = "macos")]
fn protected(action: Action) -> Result<Value, ()> {
    use std::{
        io::{Read, Write},
        path::Path,
        process::{Command, Stdio},
        time::{Duration, Instant},
    };
    let exe = std::env::current_exe().map_err(|_| ())?;
    root_owned(&exe)?;
    let python = Path::new("/Library/MangroveCustody/app/.venv/bin/python");
    let launcher = Path::new("/Library/MangroveCustody/app/scripts/custody-desktop.py");
    let config = Path::new("/Library/MangroveCustody/configuration/policy.json");
    root_owned(&python.canonicalize().map_err(|_| ())?)?;
    root_owned(python.parent().ok_or(())?)?;
    root_owned(launcher)?;
    root_owned(config)?;
    let payload = match &action {
        Action::Private(input) => serde_json::to_vec(input).map_err(|_| ())?,
        Action::Manage(input) => serde_json::to_vec(input).map_err(|_| ())?,
        Action::Setup(input) => serde_json::to_vec(input).map_err(|_| ())?,
        Action::Wallet(input) => serde_json::to_vec(input).map_err(|_| ())?,
        _ => Vec::new(),
    };
    if payload.len() > 4096 {
        return Err(());
    }
    if matches!(&action, Action::Wallet(WalletInput::Status {})) {
        return Ok(serde_json::json!({"state": "idle"}));
    }
    let mut child = Command::new(python)
        .args([
            "-I",
            launcher.to_str().ok_or(())?,
            "--config",
            config.to_str().ok_or(())?,
            "--action",
            action.argument(),
        ])
        .env_clear()
        .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| ())?;
    if let Some(mut stdin) = child.stdin.take() {
        if stdin.write_all(&payload).is_err() {
            let _ = child.kill();
            let _ = child.wait();
            return Err(());
        }
    }
    let stdout = child.stdout.take().ok_or(())?;
    let reader = std::thread::spawn(move || {
        let mut bytes = Vec::new();
        stdout.take(262145).read_to_end(&mut bytes).map(|_| bytes)
    });
    let started = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Ok(status),
            Ok(None) if started.elapsed() < Duration::from_secs(120) => {
                std::thread::sleep(Duration::from_millis(25))
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break Err(());
            }
        }
    };
    let bytes = reader.join().map_err(|_| ())?.map_err(|_| ())?;
    if !status?.success() || bytes.len() > 262144 {
        return Err(());
    }
    serde_json::from_slice(&bytes).map_err(|_| ())
}
#[cfg(not(target_os = "macos"))]
fn protected(_action: Action) -> Result<Value, ()> {
    Err(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn development_never_contacts_custody() {
        for a in [
            Action::Snapshot,
            Action::Refresh,
            Action::Open,
            Action::Setup(SetupInput::Read {}),
        ] {
            assert!(request(a).unwrap_err().contains("disabled"));
        }
    }
    #[test]
    fn operations_are_fixed() {
        assert_eq!(Action::Snapshot.argument(), "snapshot");
        assert_eq!(Action::Refresh.argument(), "refresh");
    }
    #[cfg(target_os = "macos")]
    #[test]
    fn local_checkout_is_not_a_protected_runtime() {
        assert!(root_owned(&std::env::current_exe().unwrap()).is_err());
    }
}

#[cfg(test)]
mod setup_tests {
    use super::*;
    #[test]
    fn setup_transport_is_a_closed_typed_protocol() {
        for invalid in [
            r#"{"operation":"sign","key":"x"}"#,
            r#"{"operation":"read","path":"/tmp/x"}"#,
            r#"{"operation":"prepare","budget":12,"deposit":"0"}"#,
        ] {
            assert!(serde_json::from_str::<SetupInput>(invalid).is_err());
        }
        for payload in [
            r#"{"operation":"prepare","budget":"12000000","deposit":"0"}"#,
            r#"{"operation":"approve","id":"a","digest":"b"}"#,
            r#"{"operation":"deposit","id":"a","digest":"b"}"#,
            r#"{"operation":"cancel","id":"a","digest":"b"}"#,
            r#"{"operation":"retry","id":"a"}"#,
        ] {
            let input = serde_json::from_str::<SetupInput>(payload).unwrap();
            assert!(request(Action::Setup(input))
                .unwrap_err()
                .contains("disabled"));
        }
    }
}

#[cfg(test)]
mod wallet_tests {
    use super::*;
    #[test]
    fn wallet_requests_cannot_carry_secrets_or_arbitrary_operations() {
        for invalid in [
            r#"{"operation":"import","chainId":84532,"secret":"test-secret"}"#,
            r#"{"operation":"backup","chainId":84532,"address":"a","path":"/tmp/x"}"#,
            r#"{"operation":"status","secret":"test-secret"}"#,
            r#"{"operation":"sign","chainId":84532}"#,
        ] {
            assert!(serde_json::from_str::<WalletInput>(invalid).is_err());
        }
    }
    #[test]
    fn all_wallet_actions_refuse_live_custody_in_local_builds() {
        for payload in [
            r#"{"operation":"create","chainId":84532}"#,
            r#"{"operation":"import","chainId":84532}"#,
            r#"{"operation":"backup","chainId":84532,"address":"a"}"#,
            r#"{"operation":"confirm","chainId":84532,"address":"a"}"#,
            r#"{"operation":"select","chainId":84532,"address":"a","token":"b"}"#,
            r#"{"operation":"retry","chainId":84532,"address":"a","token":"b"}"#,
            r#"{"operation":"status"}"#,
        ] {
            let input = serde_json::from_str::<WalletInput>(payload).unwrap();
            assert!(request(Action::Wallet(input))
                .unwrap_err()
                .contains("disabled"));
        }
    }
}

#[cfg(test)]
mod management_tests {
    use super::*;
    #[test]
    fn management_protocol_rejects_unknown_fields_and_local_authority() {
        let valid = r#"{"operation":"review","wallet":"w","chainId":84532,"token":"t","kind":"spending","id":"original"}"#;
        let input: ManageInput = serde_json::from_str(valid).unwrap();
        assert!(request(Action::Manage(input))
            .unwrap_err()
            .contains("disabled"));
        let launch: ManageInput = serde_json::from_str(
            r#"{"operation":"claude","wallet":"w","chainId":84532,"token":"t"}"#,
        )
        .unwrap();
        assert!(request(Action::Manage(launch))
            .unwrap_err()
            .contains("disabled"));
        let refund: ManageInput = serde_json::from_str(
            r#"{"operation":"refund","wallet":"w","chainId":8453,"token":"t","action":"approve","channel":"c","id":"original","digest":"review"}"#,
        ).unwrap();
        assert!(request(Action::Manage(refund)).unwrap_err().contains("disabled"));
        for invalid in [
            r#"{"operation":"refund","wallet":"w","chainId":8453,"token":"t","action":"approve","channel":"c","id":"original","digest":"review","privateKey":"x"}"#,
            r#"{"operation":"claude","wallet":"w","chainId":84532,"token":"t","command":"sh"}"#,
            r#"{"operation":"read","wallet":"w","chainId":84532,"token":"t","secret":"x"}"#,
            r#"{"operation":"sign","wallet":"w","chainId":84532,"token":"t"}"#,
            r#"{"operation":"decide","wallet":"w","chainId":84532,"token":"t","kind":"spending","id":"a"}"#,
        ] {
            assert!(serde_json::from_str::<ManageInput>(invalid).is_err());
        }
    }
}

#[cfg(test)]
mod private_tests {
    use super::*;
    #[test]
    fn private_protocol_is_closed_and_disabled_in_preview() {
        for payload in [
            r#"{"operation":"import","chainId":8453,"secret":"synthetic"}"#,
            r#"{"operation":"backup","chainId":8453,"address":"a"}"#,
            r#"{"operation":"create","chainId":8453}"#,
            r#"{"operation":"confirm","chainId":8453,"address":"a"}"#,
        ] {
            let input: PrivateInput = serde_json::from_str(payload).unwrap();
            let action = Action::Private(input);
            assert_eq!(action.argument(), "native-wallet");
            assert!(request(action).unwrap_err().contains("disabled"));
        }
        for payload in [
            r#"{"operation":"create","chainId":8453,"secret":"synthetic"}"#,
            r#"{"operation":"import","chainId":8453,"secret":"synthetic","path":"/tmp/x"}"#,
            r#"{"operation":"sign","chainId":8453}"#,
        ] {
            assert!(serde_json::from_str::<PrivateInput>(payload).is_err());
        }
    }
}
