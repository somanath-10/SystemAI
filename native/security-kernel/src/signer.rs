use std::io::{self, BufRead, Read, Write};

use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use serde_json::json;
use systemai_security_kernel::token::{CapabilityBinding, CapabilitySigner};
use uuid::Uuid;

const FRAME_LIMIT: usize = 262_144;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Hello,
    Issue {
        binding: CapabilityBinding,
        ttl_seconds: i64,
    },
}

pub fn serve() -> anyhow::Result<()> {
    let signer = CapabilitySigner::generate(format!("rust-{}", Uuid::new_v4().simple()));
    let input = io::stdin();
    let mut input = input.lock();
    let mut output = io::stdout().lock();
    let mut frame = Vec::new();
    loop {
        frame.clear();
        if (&mut input)
            .take((FRAME_LIMIT + 1) as u64)
            .read_until(b'\n', &mut frame)?
            == 0
        {
            return Ok(());
        }
        anyhow::ensure!(
            frame.len() <= FRAME_LIMIT && frame.last() == Some(&b'\n'),
            "invalid signer frame"
        );
        let response = match serde_json::from_slice(&frame) {
            Ok(Request::Hello) => json!({
                "protocol": 1,
                "key_id": signer.key_id(),
                "public_key": STANDARD.encode(signer.verifying_key().as_bytes()),
            }),
            Ok(Request::Issue { binding, ttl_seconds }) => {
                match signer.issue_bound(binding, ttl_seconds) {
                    Ok(token) => json!({"token": token}),
                    Err(_) => json!({"error": "invalid capability binding"}),
                }
            }
            Err(_) => json!({"error": "invalid signing request"}),
        };
        writeln!(output, "{response}")?;
        output.flush()?;
    }
}
