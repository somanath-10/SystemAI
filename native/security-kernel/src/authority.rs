use std::collections::HashMap;
use std::path::{Path, PathBuf};

use rusqlite::{params, Connection, OpenFlags};
use serde::Deserialize;
use serde_json::{json, value::RawValue, Value};
use url::Url;

use crate::models::{ResourceScope, RiskLevel};
use crate::token::{hex_sha256, CapabilityBinding, CapabilitySigner};

const HARD_DENY: &[&str] = &[
    "security.bypass",
    "credential.extract",
    "credential.dump",
    "persistence.stealth",
    "surveillance.hidden",
];
const SENSITIVE: &[&str] = &[
    "external.",
    "credential.",
    "file.delete",
    "process.terminate",
    "process.start",
    "sandbox.",
    "test.",
    "software.",
    "system.",
];

#[derive(Deserialize)]
pub struct Context {
    task_id: String,
    session_id: String,
    executor_id: String,
    device_id: String,
    autonomy_mode: Autonomy,
    allowed_roots: Vec<PathBuf>,
    allowed_browser_origins: Vec<String>,
    allowed_applications: Vec<String>,
    approval_id: Option<String>,
}

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Autonomy {
    Observe,
    Assist,
    StandardAuto,
}

#[derive(Deserialize)]
struct Definition {
    risk: RiskLevel,
    executor: String,
    reversible: bool,
}

#[derive(Deserialize)]
struct Target {
    bundle_id: Option<String>,
    path: Option<PathBuf>,
    process_id: Option<u64>,
    url: Option<String>,
}

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Trust {
    Trusted,
    Untrusted,
    Mixed,
}

#[derive(Deserialize, PartialOrd, Ord, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Sensitivity {
    Public,
    Internal,
    Sensitive,
    Secret,
}

#[derive(Deserialize)]
struct Source {
    trust_class: Trust,
    sensitivity: Sensitivity,
}

#[derive(Deserialize)]
struct Action<'a> {
    action_id: String,
    task_id: String,
    node_id: Option<String>,
    capability: String,
    target: Option<Target>,
    #[serde(borrow)]
    parameters: &'a RawValue,
    resource_scope: Vec<ResourceScope>,
    risk: RiskLevel,
    risk_hint: Option<RiskLevel>,
    requires_elevation: bool,
    requires_confirmation: bool,
    provenance: Vec<Source>,
}

pub struct Authority {
    catalog: HashMap<String, Definition>,
    approvals: PathBuf,
    home: Option<PathBuf>,
}

impl Authority {
    pub fn new(approvals: PathBuf, home: Option<PathBuf>) -> anyhow::Result<Self> {
        Ok(Self {
            catalog: serde_json::from_str(include_str!("capabilities.json"))?,
            approvals,
            home,
        })
    }

    pub fn authorize(
        &self,
        signer: &CapabilitySigner,
        payload: &RawValue,
        context: Context,
    ) -> anyhow::Result<Value> {
        let action: Action = serde_json::from_str(payload.get())?;
        let deny = |reason, risk, rule| {
            json!({"decision": {
                "decision": "deny", "reason": reason, "risk": risk, "policy_ids": [rule], "capability_token_required": false
            }})
        };
        if action.task_id != context.task_id {
            return Ok(deny(
                "Action task does not match security context.",
                RiskLevel::Critical,
                "task-binding",
            ));
        }
        let name = action.capability.as_str();
        if has_prefix(name, HARD_DENY) {
            return Ok(deny(
                "Capability is outside the SystemAI authority model.",
                RiskLevel::Critical,
                "hard-deny",
            ));
        }
        let Some(definition) = self.catalog.get(name) else {
            return Ok(deny(
                "Capability is not registered.",
                RiskLevel::High,
                "unregistered-capability",
            ));
        };
        if definition.executor != context.executor_id {
            return Ok(deny(
                "Capability does not belong to this executor.",
                RiskLevel::Critical,
                "executor-binding",
            ));
        }
        let params: Value = serde_json::from_str(action.parameters.get())?;
        anyhow::ensure!(params.is_object(), "invalid action parameters");
        let Some(allowed_scope) = self.scope(&action, &context, &params) else {
            return Ok(deny(
                "Action target is outside the task-authorized scope.",
                RiskLevel::High,
                "scope-denied",
            ));
        };
        let risk = if action.requires_elevation {
            RiskLevel::Critical
        } else {
            definition
                .risk
                .clone()
                .max(action.risk_hint.unwrap_or(action.risk))
        };
        if context.autonomy_mode == Autonomy::Observe && risk != RiskLevel::Observe {
            return Ok(deny(
                "Observe mode does not authorize mutations.",
                risk,
                "observe-only",
            ));
        }
        let reversible = definition.reversible
            && match name {
                "file.delete" => match params.get("mode") {
                    None => true,
                    Some(mode) => matches!(mode.as_str(), Some("trash" | "quarantine")),
                },
                "process.terminate" => false,
                "file.write" => params.get("backup").is_none_or(truthy),
                _ => true,
            };
        let isolation = if matches!(name, "sandbox.run" | "test.run") {
            Some(
                params
                    .get("profile")
                    .and_then(Value::as_str)
                    .unwrap_or("read_only"),
            )
        } else if action.requires_elevation {
            Some("approved_elevated_host_operation")
        } else {
            None
        };
        let untrusted = action
            .provenance
            .iter()
            .any(|source| source.trust_class != Trust::Trusted);
        let required = action.requires_confirmation
            || action.requires_elevation
            || risk >= RiskLevel::High
            || (untrusted && has_prefix(name, SENSITIVE))
            || matches!(
                name,
                "browser.click"
                    | "browser.fill"
                    | "browser.download"
                    | "browser.upload"
                    | "ui.click"
                    | "ui.set_value"
            )
            || (context.autonomy_mode == Autonomy::Assist && risk >= RiskLevel::Medium);
        let hash = hex_sha256(payload.get().as_bytes());
        let approval = if required {
            if let Some(id) = context.approval_id.as_deref() {
                let db =
                    Connection::open_with_flags(&self.approvals, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
                let approved: bool = db.query_row(
                    "SELECT EXISTS (SELECT 1 FROM approvals WHERE approval_id=?1 AND action_id=?2 AND task_id=?3
                                    AND action_hash=?4 AND approved=1)",
                    params![id, action.action_id, action.task_id, hash], |row| row.get(0),
                )?;
                approved.then(|| id.to_owned())
            } else {
                None
            }
        } else {
            None
        };
        let allowed = !required || approval.is_some();
        let mut result = json!({"decision": {
            "decision": if allowed { "allow" } else { "require_approval" },
            "reason": if allowed { "Action is registered, scoped, policy-compliant, and authorized." }
                      else { "Canonical policy requires explicit approval before this action." },
            "risk": risk, "canonical_reversible": reversible, "required_isolation": isolation,
            "policy_ids": [if allowed { "canonical-policy" } else { "canonical-approval" }],
            "allowed_scope": allowed_scope,
        }});
        if allowed {
            let mut constraints = Vec::new();
            if untrusted {
                constraints.push("contains_untrusted_provenance".to_owned());
            }
            match action
                .provenance
                .iter()
                .map(|entry| &entry.sensitivity)
                .max()
            {
                Some(Sensitivity::Secret) => constraints.push("sensitivity:secret".into()),
                Some(Sensitivity::Sensitive) => constraints.push("sensitivity:sensitive".into()),
                _ => {}
            }
            result["capability_token"] = json!(signer.issue_bound(
                CapabilityBinding {
                    executor_id: context.executor_id,
                    session_id: context.session_id,
                    device_id: context.device_id,
                    task_id: action.task_id,
                    node_id: action.node_id,
                    action_id: action.action_id,
                    action_hash: hash,
                    capability_name: action.capability,
                    resource_scope: allowed_scope,
                    parameter_hash: hex_sha256(action.parameters.get().as_bytes()),
                    approval_id: approval.clone(),
                    provenance_constraints: constraints,
                },
                60
            )?);
            result["approval_id"] = json!(approval);
        }
        Ok(result)
    }

    fn scope(
        &self,
        action: &Action,
        context: &Context,
        params: &Value,
    ) -> Option<Vec<ResourceScope>> {
        let name = &action.capability;
        let target = action.target.as_ref();
        if name != "application.list"
            && has_prefix(
                name,
                &["application.", "window.", "ui.", "keyboard.", "screen."],
            )
        {
            let bundle = target?.bundle_id.as_deref()?;
            if !context
                .allowed_applications
                .iter()
                .any(|allowed| allowed.eq_ignore_ascii_case(bundle))
            {
                return None;
            }
            // Resolve a bundle through the desktop adapter instead of trusting a caller-supplied PID.
            if target?.process_id.is_some() || params.get("pid").is_some_and(truthy) {
                return None;
            }
            if params
                .get("bundle_id")
                .filter(|value| truthy(value))
                .is_some_and(|value| {
                    !value
                        .as_str()
                        .is_some_and(|requested| bundle.eq_ignore_ascii_case(requested))
                })
                || action.resource_scope.iter().any(|scope| {
                    scope.kind == "application" && !bundle.eq_ignore_ascii_case(&scope.value)
                })
            {
                return None;
            }
        }
        let parameters: &[&str] = match name.as_str() {
            "file.move" => &["destination"],
            "process.start" => &["cwd", "stdout_path", "stderr_path"],
            "sandbox.run" | "test.run" => &["cwd"],
            "browser.upload" => &["path"],
            "git.inspect"
            | "environment.inspect"
            | "package.inspect"
            | "log.inspect"
            | "container.inspect" => &["project_root"],
            _ => &[],
        };
        let mut paths: Vec<&Path> = action
            .resource_scope
            .iter()
            .filter(|scope| scope.kind == "filesystem")
            .map(|scope| Path::new(&scope.value))
            .collect();
        let target_path = target
            .and_then(|value| value.path.as_deref())
            .filter(|path| !path.as_os_str().is_empty());
        paths.extend(target_path);
        for key in parameters {
            if let Some(value) = params.get(key).filter(|v| !v.is_null() && *v != "") {
                paths.push(Path::new(value.as_str()?));
            }
        }
        if target_path.is_none() {
            let default_path_key = match name.as_str() {
                "process.start" | "sandbox.run" | "test.run" => Some("cwd"),
                "git.inspect"
                | "environment.inspect"
                | "package.inspect"
                | "log.inspect"
                | "container.inspect" => Some("project_root"),
                _ => None,
            };
            if default_path_key.is_some_and(|key| !params.get(key).is_some_and(truthy)) {
                paths.push(Path::new("."));
            }
        }
        if !paths.is_empty() {
            let roots: Vec<PathBuf> = context
                .allowed_roots
                .iter()
                .map(|path| self.resolve(path))
                .collect::<Option<_>>()?;
            for path in paths {
                let resolved = self.resolve(path)?;
                if !roots.iter().any(|root| resolved.starts_with(root)) {
                    return None;
                }
            }
        }
        let browser = name.starts_with("browser.");
        if browser || name == "http.health" {
            let target_url = target
                .and_then(|value| value.url.as_deref())
                .filter(|url| !url.is_empty());
            let parameter_url = match params.get("url").filter(|value| truthy(value)) {
                Some(value) => Some(value.as_str()?),
                None => None,
            };
            if target_url.or(parameter_url).is_none() {
                return None;
            }
            if browser && name != "browser.navigate" && target_url.is_none() {
                return None;
            }
            for url in target_url.into_iter().chain(parameter_url) {
                let parsed = web_url(url)?;
                if browser {
                    if (parsed.scheme() == "http" && !loopback(&parsed))
                        || !context
                            .allowed_browser_origins
                            .iter()
                            .filter_map(|origin| web_url(origin))
                            .any(|allowed| allowed.origin() == parsed.origin())
                        || action.resource_scope.iter().any(|scope| {
                            scope.kind == "browser_origin"
                                && !web_url(&scope.value)
                                    .is_some_and(|declared| declared.origin() == parsed.origin())
                        })
                    {
                        return None;
                    }
                } else if !loopback(&parsed) {
                    return None;
                }
            }
        }
        if name == "database.inspect"
            && !matches!(
                params
                    .get("host")
                    .map(Value::as_str)
                    .unwrap_or(Some("127.0.0.1")),
                Some("127.0.0.1" | "::1" | "localhost")
            )
        {
            return None;
        }
        if !action.resource_scope.is_empty() {
            return Some(action.resource_scope.clone());
        }
        Some(
            target_path
                .into_iter()
                .map(|path| ResourceScope {
                    kind: "filesystem".into(),
                    value: path.to_string_lossy().into_owned(),
                    recursive: false,
                    permissions: vec![],
                })
                .collect(),
        )
    }

    fn resolve(&self, path: &Path) -> Option<PathBuf> {
        let expanded = if let Ok(tail) = path.strip_prefix("~") {
            self.home.as_ref()?.join(tail)
        } else {
            path.to_path_buf()
        };
        let path = std::path::absolute(expanded).ok()?;
        resolve_with_missing_tail(&path)
    }
}

fn resolve_with_missing_tail(path: &Path) -> Option<PathBuf> {
    match path.canonicalize() {
        Ok(existing) => Some(existing),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            if path.symlink_metadata().is_ok() {
                return None;
            }
            let name = path.file_name()?;
            Some(resolve_with_missing_tail(path.parent()?)?.join(name))
        }
        Err(_) => None,
    }
}

fn has_prefix(name: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|prefix| name.starts_with(prefix))
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64().is_some_and(|number| number != 0.0),
        Value::String(value) => !value.is_empty(),
        Value::Array(value) => !value.is_empty(),
        Value::Object(value) => !value.is_empty(),
    }
}

fn web_url(value: &str) -> Option<Url> {
    if value.contains('\\') || value.chars().any(char::is_control) {
        return None;
    }
    if !value.starts_with("http://") && !value.starts_with("https://") {
        return None;
    }
    let authority = value.split_once("://")?.1.split(['/', '?', '#']).next()?;
    let parsed = Url::parse(value).ok()?;
    (!authority.contains('@') && parsed.host().is_some()).then_some(parsed)
}

fn loopback(url: &Url) -> bool {
    matches!(url.host_str(), Some("127.0.0.1" | "localhost" | "[::1]"))
}
