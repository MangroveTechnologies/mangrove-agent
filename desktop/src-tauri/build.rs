fn main() {
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "wallet_setup",
            "wallet_action",
            "desktop_mode",
            "read_snapshot",
            "refresh_balances",
            "open_protected_ui",
        ]),
    ))
    .expect("failed to build desktop ACL");
}
