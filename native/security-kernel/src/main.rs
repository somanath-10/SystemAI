use std::io::{self, BufRead, Write};
use std::path::PathBuf;

use systemai_security_kernel::models::{ActionIntent, CapabilityDefinition};
use systemai_security_kernel::policy::canonicalize;

mod signer;

fn main() -> anyhow::Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if let [mode, database, home] = args.as_slice() {
        anyhow::ensure!(mode == "--authority", "unknown kernel arguments");
        return signer::serve(PathBuf::from(database), PathBuf::from(home));
    }
    anyhow::ensure!(args.is_empty(), "unknown kernel arguments");
    let stdin = io::stdin();
    let mut stdout = io::stdout().lock();
    for line in stdin.lock().lines() {
        let line = line?;
        if line.trim().is_empty() { continue; }
        let req: serde_json::Value = serde_json::from_str(&line)?;
        let op = req.get("op").and_then(|x| x.as_str()).unwrap_or("");
        let response = match op {
            "health" => serde_json::json!({"ok": true, "version": env!("CARGO_PKG_VERSION")}),
            "canonicalize" => {
                let action: ActionIntent = serde_json::from_value(req.get("action").cloned().unwrap_or_default())?;
                let capability: CapabilityDefinition = serde_json::from_value(req.get("capability").cloned().unwrap_or_default())?;
                serde_json::to_value(canonicalize(&action, &capability))?
            }
            _ => serde_json::json!({"error": "unsupported operation"}),
        };
        writeln!(stdout, "{}", serde_json::to_string(&response)?)?;
        stdout.flush()?;
    }
    Ok(())
}
