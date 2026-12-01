use std::io::{self, BufRead, Read, Write};
use std::path::PathBuf;

use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use serde_json::{json, value::RawValue};
use systemai_security_kernel::authority::{Authority, Context};
use systemai_security_kernel::token::CapabilitySigner;
use uuid::Uuid;

const FRAME_LIMIT: usize = 262_144;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    op: String,
    action: Option<Box<RawValue>>,
    context: Option<Context>,
}

pub fn serve(database: PathBuf, home: PathBuf) -> anyhow::Result<()> {
    anyhow::ensure!(
        database.is_absolute() && home.is_absolute(),
        "authority paths must be absolute"
    );
    let authority = Authority::new(database, Some(home))?;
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
            Ok(Request {
                op,
                action: None,
                context: None,
            }) if op == "hello" => json!({
                "protocol": 2,
                "key_id": signer.key_id(),
                "public_key": STANDARD.encode(signer.verifying_key().as_bytes()),
            }),
            Ok(Request {
                op,
                action: Some(action),
                context: Some(context),
            }) if op == "authorize" => match authority.authorize(&signer, &action, context) {
                Ok(result) => result,
                Err(_) => json!({"error": "authority could not evaluate the action"}),
            },
            _ => json!({"error": "invalid authority request"}),
        };
        writeln!(output, "{response}")?;
        output.flush()?;
    }
}
