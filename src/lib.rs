use std::collections::HashSet;
use std::fs::File;
use std::io::{BufRead, BufReader, Seek, SeekFrom};
use std::sync::OnceLock;

use memchr::memmem;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySet, PyTuple};
use regex::Regex;

/// Extract plain text from an NSArchiver attributedBody blob.
///
/// Scans for b"NSString" marker, then b"\x01+", reads length byte, slices UTF-8 text.
#[pyfunction]
fn extract_attributed_body_text(blob: &[u8]) -> String {
    if blob.is_empty() {
        return String::new();
    }

    let ns_string = b"NSString";
    let finder = memmem::Finder::new(ns_string);
    let idx = match finder.find(blob) {
        Some(i) => i,
        None => return String::new(),
    };

    let search_start = idx + ns_string.len();
    let marker = b"\x01+";
    let marker_finder = memmem::Finder::new(marker);
    let plus_idx = match marker_finder.find(&blob[search_start..]) {
        Some(i) => search_start + i,
        None => return String::new(),
    };

    let length_offset = plus_idx + 2;
    if length_offset >= blob.len() {
        return String::new();
    }

    let text_len = blob[length_offset] as usize;
    let text_start = length_offset + 1;
    let text_end = text_start + text_len;
    if text_end > blob.len() {
        return String::from_utf8_lossy(&blob[text_start..]).into_owned();
    }

    String::from_utf8_lossy(&blob[text_start..text_end]).into_owned()
}

fn lsof_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            // IPv4 `1.2.3.4:443` or bracketed IPv6 `[2607:f8b0::1]:443`.
            // IPv6 used to be dropped (71 of 75 live connections on Dec 7).
            r"^(\S+)\s+\d+\s+\S+\s+\S+\s+IPv[46]\s+\S+\s+\S+\s+TCP\s+\S+->(\d+\.\d+\.\d+\.\d+|\[[0-9A-Fa-f:.%\w]+\]):(\d+)\s+\(ESTABLISHED\)"
        ).unwrap()
    })
}

/// Parse lsof -i -P -n output into a set of (process_name, remote_ip, remote_port) tuples.
#[pyfunction]
fn parse_lsof_output<'py>(py: Python<'py>, output: &str) -> PyResult<Bound<'py, PySet>> {
    let re = lsof_regex();

    let mut set = HashSet::new();
    for line in output.lines() {
        if let Some(caps) = re.captures(line) {
            let process = caps[1].to_string();
            let ip = caps[2].trim_start_matches('[').trim_end_matches(']').to_string();
            let port: u16 = caps[3].parse().unwrap_or(0);
            set.insert((process, ip, port));
        }
    }

    let pyset = PySet::empty(py)?;
    for (process, ip, port) in set {
        let tuple = PyTuple::new(py, [
            process.into_pyobject(py)?.into_any(),
            ip.into_pyobject(py)?.into_any(),
            port.into_pyobject(py)?.into_any(),
        ])?;
        pyset.add(tuple)?;
    }
    Ok(pyset)
}

fn extract_content(msg: &serde_json::Value) -> String {
    let content = &msg["content"];
    if let Some(s) = content.as_str() {
        return s.to_string();
    }
    if let Some(arr) = content.as_array() {
        let texts: Vec<&str> = arr
            .iter()
            .filter_map(|b| {
                if b.get("type")?.as_str()? == "text" {
                    b.get("text")?.as_str()
                } else {
                    None
                }
            })
            .collect();
        return texts.join(" ");
    }
    String::new()
}

fn tool_input_preview(tool_name: &str, tool_input: &serde_json::Value) -> String {
    match tool_name {
        "Bash" => tool_input
            .get("command")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        "Read" | "Glob" => tool_input
            .get("file_path")
            .or_else(|| tool_input.get("pattern"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        "Write" => {
            let path = tool_input
                .get("file_path")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let size = tool_input
                .get("content")
                .and_then(|v| v.as_str())
                .map(|s| s.len())
                .unwrap_or(0);
            format!("{path} ({size} chars)")
        }
        "Edit" => tool_input
            .get("file_path")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        "Grep" => {
            let pattern = tool_input
                .get("pattern")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let path = tool_input
                .get("path")
                .and_then(|v| v.as_str())
                .unwrap_or(".");
            format!("/{pattern}/ in {path}")
        }
        "Task" => tool_input
            .get("description")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        _ => {
            let s = serde_json::to_string(tool_input).unwrap_or_default();
            truncate_str(&s, 200).to_string()
        }
    }
}

fn parse_iso_ts(ts_str: &str) -> Option<f64> {
    let s = ts_str.replace('Z', "+00:00");

    let (date_part, rest) = s.split_once('T')?;
    let date_parts: Vec<&str> = date_part.split('-').collect();
    if date_parts.len() != 3 {
        return None;
    }
    let year: i64 = date_parts[0].parse().ok()?;
    let month: i64 = date_parts[1].parse().ok()?;
    let day: i64 = date_parts[2].parse().ok()?;

    let (time_str, tz_offset_secs) = if let Some(idx) = rest.rfind('+') {
        if idx > 0 {
            let tz_str = &rest[idx + 1..];
            let tz_parts: Vec<&str> = tz_str.split(':').collect();
            let tz_hours: i64 = tz_parts.first().and_then(|s| s.parse().ok()).unwrap_or(0);
            let tz_mins: i64 = tz_parts.get(1).and_then(|s| s.parse().ok()).unwrap_or(0);
            (&rest[..idx], tz_hours * 3600 + tz_mins * 60)
        } else {
            (rest, 0i64)
        }
    } else if let Some(idx) = rest.rfind('-') {
        if idx > 6 {
            let tz_str = &rest[idx + 1..];
            let tz_parts: Vec<&str> = tz_str.split(':').collect();
            let tz_hours: i64 = tz_parts.first().and_then(|s| s.parse().ok()).unwrap_or(0);
            let tz_mins: i64 = tz_parts.get(1).and_then(|s| s.parse().ok()).unwrap_or(0);
            (&rest[..idx], -(tz_hours * 3600 + tz_mins * 60))
        } else {
            (rest, 0i64)
        }
    } else {
        (rest, 0i64)
    };

    let time_parts: Vec<&str> = time_str.split(':').collect();
    if time_parts.len() < 2 {
        return None;
    }
    let hour: i64 = time_parts[0].parse().ok()?;
    let minute: i64 = time_parts[1].parse().ok()?;
    let second_str = time_parts.get(2).unwrap_or(&"0");
    let sec_parts: Vec<&str> = second_str.split('.').collect();
    let sec: i64 = sec_parts[0].parse().ok()?;
    let frac: f64 = if sec_parts.len() > 1 {
        let frac_str = sec_parts[1];
        let frac_val: f64 = frac_str.parse().ok()?;
        frac_val / 10f64.powi(frac_str.len() as i32)
    } else {
        0.0
    };

    let days = days_from_epoch(year, month, day)?;
    let epoch_secs = days * 86400 + hour * 3600 + minute * 60 + sec;
    Some(epoch_secs as f64 + frac - tz_offset_secs as f64)
}

fn days_from_epoch(year: i64, month: i64, day: i64) -> Option<i64> {
    let (y, m) = if month <= 2 {
        (year - 1, month + 9)
    } else {
        (year, month - 3)
    };
    let era = y / 400;
    let yoe = y - era * 400;
    let doy = (153 * m + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    Some(days)
}

fn truncate_str(s: &str, max_len: usize) -> &str {
    if s.len() <= max_len {
        s
    } else {
        let mut end = max_len;
        while end > 0 && !s.is_char_boundary(end) {
            end -= 1;
        }
        &s[..end]
    }
}

struct TranscriptEvent {
    timestamp: f64,
    session_id: String,
    message_type: String,
    content_preview: String,
    project_path: String,
    agent_id: String,
    cwd: String,
}

/// Max chars kept from a tool result (they can be whole files / logs).
const TOOL_RESULT_PREVIEW_LEN: usize = 2000;

fn tool_result_text(block: &serde_json::Value) -> String {
    match block.get("content") {
        Some(serde_json::Value::String(s)) => s.clone(),
        Some(serde_json::Value::Array(arr)) => arr
            .iter()
            .filter_map(|b| {
                if b.get("type")?.as_str()? == "text" {
                    b.get("text")?.as_str()
                } else {
                    None
                }
            })
            .collect::<Vec<&str>>()
            .join(" "),
        Some(v) => v.to_string(),
        None => String::new(),
    }
}

/// The app can glue `<system-reminder>…</system-reminder>` blocks onto what
/// the person typed; keep only their words.
fn strip_reminders(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(i) = rest.find("<system-reminder>") {
        out.push_str(&rest[..i]);
        match rest[i..].find("</system-reminder>") {
            Some(j) => rest = &rest[i + j + "</system-reminder>".len()..],
            None => { rest = ""; break; }
        }
    }
    out.push_str(rest);
    out.trim().to_string()
}

fn parse_transcript_impl(
    path: &str,
    since_offset: u64,
    preview_len: usize,
) -> Result<(Vec<TranscriptEvent>, u64), String> {
    let file_path = std::path::Path::new(path);
    let stem = file_path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_string();
    let parent = file_path.parent();
    // Subagent transcripts live at <project>/<session>/subagents/agent-<id>.jsonl.
    // Attribute them to the parent session and project instead of
    // session_id="agent-<id>" / project_path=".../subagents".
    let in_subagents = parent
        .and_then(|p| p.file_name())
        .and_then(|n| n.to_str())
        == Some("subagents");
    let (default_session, project_path, file_agent_id) = if in_subagents {
        let session_dir = parent.and_then(|p| p.parent());
        let session = session_dir
            .and_then(|d| d.file_name())
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_string();
        let project = session_dir
            .and_then(|d| d.parent())
            .and_then(|p| p.to_str())
            .unwrap_or("")
            .to_string();
        (session, project, stem.trim_start_matches("agent-").to_string())
    } else {
        let project = parent.and_then(|p| p.to_str()).unwrap_or("").to_string();
        (stem.clone(), project, String::new())
    };
    // A workflow's agents write their own top-level transcripts
    // (workflow-agent-<id>.jsonl); every turn in them is a brief, never the
    // person typing.
    let workflow_agent = stem.starts_with("workflow-agent-");
    let file_agent_id = if workflow_agent {
        stem.trim_start_matches("workflow-agent-").to_string()
    } else {
        file_agent_id
    };
    let mut tool_names: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();

    let file = File::open(path).map_err(|e| e.to_string())?;
    let mut reader = BufReader::new(file);
    reader
        .seek(SeekFrom::Start(since_offset))
        .map_err(|e| e.to_string())?;

    let mut events = Vec::new();
    let mut line_buf = String::new();
    // Offset just past the last complete (newline-terminated) line. A line
    // still being written must be re-read next time, not skipped.
    let mut consumed = since_offset;

    loop {
        line_buf.clear();
        let bytes_read = reader.read_line(&mut line_buf).map_err(|e| e.to_string())?;
        if bytes_read == 0 {
            break;
        }
        if !line_buf.ends_with('\n') {
            break;
        }
        consumed += bytes_read as u64;

        let trimmed = line_buf.trim();
        if trimmed.is_empty() {
            continue;
        }

        let entry: serde_json::Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(_) => continue,
        };

        let event_type = entry
            .get("type")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let ts_str = entry
            .get("timestamp")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let ts = if !ts_str.is_empty() {
            parse_iso_ts(ts_str).unwrap_or(0.0)
        } else {
            0.0
        };
        let session_id = entry
            .get("sessionId")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .unwrap_or_else(|| default_session.clone());
        let agent_id = entry
            .get("agentId")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
            .unwrap_or_else(|| file_agent_id.clone());

        let cwd = entry
            .get("cwd")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();

        match event_type {
            // Session renamed in Claude Code: surfaced as a pseudo-event so
            // the collector can name the session (no timestamp on the line).
            "custom-title" => {
                if let Some(title) = entry.get("customTitle").and_then(|v| v.as_str()) {
                    if !title.trim().is_empty() {
                        events.push(TranscriptEvent {
                            timestamp: ts,
                            session_id: session_id.clone(),
                            message_type: "session_title".to_string(),
                            content_preview: truncate_str(title.trim(), 200).to_string(),
                            project_path: project_path.clone(),
                            agent_id: agent_id.clone(),
                            cwd: cwd.clone(),
                        });
                    }
                }
            }
            "user" => {
                let msg = &entry["message"];
                // Tool results now arrive inside user turns as
                // content[].type == "tool_result" (no more "progress" lines).
                if let Some(arr) = msg.get("content").and_then(|v| v.as_array()) {
                    for block in arr {
                        if block.get("type").and_then(|v| v.as_str()) != Some("tool_result") {
                            continue;
                        }
                        let id = block.get("tool_use_id").and_then(|v| v.as_str()).unwrap_or("");
                        let name = tool_names.get(id).map(|s| s.as_str()).unwrap_or("unknown");
                        let text = tool_result_text(block);
                        events.push(TranscriptEvent {
                            timestamp: ts,
                            session_id: session_id.clone(),
                            message_type: format!("tool_result:{name}"),
                            content_preview: truncate_str(
                                &text, preview_len.min(TOOL_RESULT_PREVIEW_LEN),
                            ).to_string(),
                            project_path: project_path.clone(),
                            cwd: cwd.clone(),
                            agent_id: agent_id.clone(),
                        });
                    }
                }
                let content = strip_reminders(&extract_content(msg));
                let trimmed_content = content.trim();
                if trimmed_content.is_empty() {
                    continue;
                }
                // Skip system-generated messages (not actual user input)
                if trimmed_content.starts_with("<task-notification") ||
                   trimmed_content.starts_with("This session is being continued") {
                    continue;
                }
                // Who wrote the turn: the transcript says. A scheduled wake-up
                // is kept, apart from what the person typed; text the app adds
                // (reminders, skill text, other sessions' messages, compaction
                // summaries) is no one's turn. Older transcripts don't say.
                let flag = |k: &str| entry.get(k).and_then(|v| v.as_bool()).unwrap_or(false);
                let origin = entry.get("turnOrigin").and_then(|v| v.as_str()).unwrap_or("");
                let source = entry.get("promptSource").and_then(|v| v.as_str()).unwrap_or("");
                let kind = if origin == "scheduled" {
                    "scheduled"
                } else if flag("isSidechain") || workflow_agent {
                    "agent"  // a brief one agent wrote for another
                } else if flag("isCompactSummary") || flag("isVisibleInTranscriptOnly")
                    || flag("isMeta") || source == "system" {
                    continue;
                } else {
                    "user"
                };
                events.push(TranscriptEvent {
                    timestamp: ts,
                    session_id: session_id.clone(),
                    message_type: kind.to_string(),
                    content_preview: truncate_str(&content, preview_len).to_string(),
                    project_path: project_path.clone(),
                    cwd: cwd.clone(),
                    agent_id: agent_id.clone(),
                });
            }
            "assistant" => {
                let msg = &entry["message"];
                let content_blocks = match msg.get("content").and_then(|v| v.as_array()) {
                    Some(arr) => arr,
                    None => continue,
                };

                for block in content_blocks {
                    let block_type = block
                        .get("type")
                        .and_then(|v| v.as_str())
                        .unwrap_or("");

                    match block_type {
                        "text" => {
                            let text = block
                                .get("text")
                                .and_then(|v| v.as_str())
                                .unwrap_or("");
                            events.push(TranscriptEvent {
                                timestamp: ts,
                                session_id: session_id.clone(),
                                message_type: "assistant_text".to_string(),
                                content_preview: truncate_str(text, preview_len).to_string(),
                                project_path: project_path.clone(),
                                cwd: cwd.clone(),
                                agent_id: agent_id.clone(),
                            });
                        }
                        "tool_use" => {
                            let tool_name = block
                                .get("name")
                                .and_then(|v| v.as_str())
                                .unwrap_or("");
                            let empty_obj = serde_json::Value::Object(serde_json::Map::new());
                            let tool_input = block
                                .get("input")
                                .unwrap_or(&empty_obj);
                            if let Some(id) = block.get("id").and_then(|v| v.as_str()) {
                                tool_names.insert(id.to_string(), tool_name.to_string());
                            }
                            let preview = tool_input_preview(tool_name, tool_input);
                            events.push(TranscriptEvent {
                                timestamp: ts,
                                session_id: session_id.clone(),
                                message_type: format!("tool_use:{tool_name}"),
                                content_preview: truncate_str(&preview, preview_len)
                                    .to_string(),
                                project_path: project_path.clone(),
                                cwd: cwd.clone(),
                                agent_id: agent_id.clone(),
                            });
                        }
                        _ => {}
                    }
                }
            }
            "progress" => {
                let data = &entry["data"];
                let subtype = data
                    .get("type")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                if subtype == "tool_result" {
                    let tool_name = data
                        .get("tool_name")
                        .and_then(|v| v.as_str())
                        .unwrap_or("");
                    let output_str = match data.get("output") {
                        Some(v) => match v.as_str() {
                            Some(s) => s.to_string(),
                            None => v.to_string(),
                        },
                        None => String::new(),
                    };
                    events.push(TranscriptEvent {
                        timestamp: ts,
                        session_id: session_id.clone(),
                        message_type: format!("tool_result:{tool_name}"),
                        content_preview: truncate_str(&output_str, preview_len).to_string(),
                        project_path: project_path.clone(),
                        cwd: cwd.clone(),
                        agent_id: agent_id.clone(),
                    });
                }
            }
            _ => {}
        }
    }

    Ok((events, consumed))
}

/// Parse a JSONL transcript file into structured events.
///
/// Returns (list_of_event_dicts, final_file_offset).
#[pyfunction]
#[pyo3(signature = (path, since_offset=0, preview_len=500))]
fn parse_transcript<'py>(
    py: Python<'py>,
    path: &str,
    since_offset: u64,
    preview_len: usize,
) -> PyResult<(Bound<'py, PyList>, u64)> {
    let (events, final_offset) = parse_transcript_impl(path, since_offset, preview_len)
        .map_err(|e| pyo3::exceptions::PyIOError::new_err(e))?;

    let py_list = PyList::empty(py);
    for ev in &events {
        let dict = PyDict::new(py);
        dict.set_item("timestamp", ev.timestamp)?;
        dict.set_item("session_id", &ev.session_id)?;
        dict.set_item("agent_id", &ev.agent_id)?;
        dict.set_item("message_type", &ev.message_type)?;
        dict.set_item("content_preview", &ev.content_preview)?;
        dict.set_item("project_path", &ev.project_path)?;
        dict.set_item("cwd", &ev.cwd)?;
        py_list.append(dict)?;
    }

    Ok((py_list, final_offset))
}

#[pymodule]
fn snoopy_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(extract_attributed_body_text, m)?)?;
    m.add_function(wrap_pyfunction!(parse_lsof_output, m)?)?;
    m.add_function(wrap_pyfunction!(parse_transcript, m)?)?;
    Ok(())
}
