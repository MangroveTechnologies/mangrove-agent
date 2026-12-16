#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
mod bridge;

#[tauri::command]
fn desktop_mode() -> &'static str {
    if cfg!(all(feature = "installed-custody", target_os = "macos", not(debug_assertions))) {
        "protected"
    } else {
        "demo"
    }
}
async fn run(action: bridge::Action) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || bridge::request(action))
        .await
        .map_err(|_| "The protected desktop connection is unavailable.".to_string())?
}
#[tauri::command]
async fn read_snapshot() -> Result<serde_json::Value, String> {
    run(bridge::Action::Snapshot).await
}
#[tauri::command]
async fn refresh_balances() -> Result<serde_json::Value, String> {
    run(bridge::Action::Refresh).await
}
#[tauri::command]
async fn open_protected_ui() -> Result<serde_json::Value, String> {
    run(bridge::Action::Open).await
}
#[tauri::command]
async fn wallet_setup(request: bridge::SetupInput) -> Result<serde_json::Value, String> {
    run(bridge::Action::Setup(request)).await
}
#[tauri::command]
async fn wallet_action(request: bridge::WalletInput) -> Result<serde_json::Value, String> {
    run(bridge::Action::Wallet(request)).await
}
#[tauri::command]
async fn private_wallet_action(window: tauri::WebviewWindow, request: bridge::PrivateInput) -> Result<serde_json::Value, String> {
    let url = window.url().map_err(|_| "Protected window unavailable.".to_string())?;
    if window.label() != "main" || url.scheme() != "tauri" || url.host_str() != Some("localhost") {
        return Err("Private actions require the installed wallet window.".into());
    }
    run(bridge::Action::Private(request)).await
}
#[tauri::command]
async fn wallet_manage(request: bridge::ManageInput) -> Result<serde_json::Value, String> {
    run(bridge::Action::Manage(request)).await
}
fn main() {
    // Packaging probes build configuration without starting a window or custody I/O.
    if std::env::args().nth(1).as_deref() == Some("--check-release-package") {
        if cfg!(all(target_os = "macos", feature = "installed-custody", not(debug_assertions))) {
            println!("mangrove-protected-release-v1");
            return;
        }
        std::process::exit(1);
    }
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            desktop_mode,
            read_snapshot,
            refresh_balances,
            open_protected_ui,
            wallet_setup,
            wallet_action,
            private_wallet_action,
            wallet_manage
        ])
        .run(tauri::generate_context!())
        .expect("desktop startup failed");
}
