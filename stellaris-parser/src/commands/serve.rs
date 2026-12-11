//! Session mode server for the Stellaris parser.
//!
//! Loads and parses a save file once, then responds to JSON requests via stdin/stdout.
//! This eliminates re-parsing overhead when making multiple queries against the same save.

use crate::error::{ErrorKind, SCHEMA_VERSION, TOOL_VERSION};
use aho_corasick::AhoCorasick;
use anyhow::{Context, Result};
use serde::ser::SerializeMap;
use serde::{Deserialize, Serialize, Serializer};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::io::{self, BufRead, BufWriter, Write};

/// Request types for session mode
#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Request {
    ExtractSections {
        sections: Vec<String>,
    },
    IterSection {
        section: String,
        #[serde(default = "default_batch_size")]
        batch_size: usize,
    },
    GetEntry {
        section: String,
        key: String,
    },
    GetEntries {
        section: String,
        keys: Vec<String>,
        #[serde(default)]
        fields: Option<Vec<String>>,
    },
    CountKeys {
        keys: Vec<String>,
    },
    ContainsTokens {
        tokens: Vec<String>,
    },
    ContainsKv {
        pairs: Vec<(String, String)>,
    },
    GetCountrySummaries {
        fields: Vec<String>,
    },
    /// Batch multiple operations in a single request to reduce IPC overhead
    Multi {
        ops: Vec<MultiOp>,
    },
    Close,
}

/// Operations that can be batched in a multi-op request.
/// Note: IterSection and Close are excluded as they have special handling requirements.
#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum MultiOp {
    ExtractSections {
        sections: Vec<String>,
    },
    GetEntry {
        section: String,
        key: String,
    },
    GetEntries {
        section: String,
        keys: Vec<String>,
        #[serde(default)]
        fields: Option<Vec<String>>,
    },
    CountKeys {
        keys: Vec<String>,
    },
    ContainsTokens {
        tokens: Vec<String>,
    },
    ContainsKv {
        pairs: Vec<(String, String)>,
    },
    GetCountrySummaries {
        fields: Vec<String>,
    },
}

/// Default batch size for iter_section (100 entries per message)
fn default_batch_size() -> usize {
    100
}

/// Successful response wrapper
#[derive(Debug, Serialize)]
struct SuccessResponse {
    ok: bool,
    #[serde(flatten)]
    data: ResponseData,
}

/// Response data variants
#[derive(Debug, Serialize)]
#[serde(untagged)]
#[allow(dead_code)] // Some variants reserved for future streaming modes
enum ResponseData {
    Extract {
        data: Value,
    },
    SingleEntry {
        entry: Value,
        found: bool,
    },
    MultipleEntries {
        entries: Vec<Value>,
    },
    StreamHeader {
        stream: bool,
        op: String,
        section: String,
    },
    StreamEntry {
        entry: EntryData,
    },
    StreamBatch {
        entries: Vec<EntryData>,
    },
    StreamDone {
        done: bool,
        op: String,
        section: String,
    },
    Closed {
        closed: bool,
    },
    KeyCounts {
        counts: HashMap<String, usize>,
    },
    TokenMatches {
        matches: HashMap<String, bool>,
    },
    KvMatches {
        matches: HashMap<String, bool>,
    },
    CountrySummaries {
        countries: Vec<Value>,
    },
}

#[derive(Debug, Serialize)]
struct EntryData {
    key: String,
    value: Value,
}

/// Error response matching the ParserError contract
#[derive(Debug, Serialize)]
struct ErrorResponse {
    ok: bool,
    error: String,
    message: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    line: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    col: Option<u32>,
    exit_code: i32,
    schema_version: u32,
    tool_version: &'static str,
    game: &'static str,
}

impl ErrorResponse {
    fn new(error: &str, message: &str, exit_code: i32) -> Self {
        Self {
            ok: false,
            error: error.to_string(),
            message: message.to_string(),
            line: None,
            col: None,
            exit_code,
            schema_version: SCHEMA_VERSION,
            tool_version: TOOL_VERSION,
            game: "stellaris",
        }
    }
}

/// Parsed save data held in memory for the session
struct ParsedSave {
    gamestate: HashMap<String, Value>,
    gamestate_bytes: Vec<u8>, // Keep for token scanning with Aho-Corasick
    meta: Option<HashMap<String, Value>>,
}

impl ParsedSave {
    /// Load and parse a .sav file
    fn load(path: &str) -> Result<Self> {
        let (gamestate_bytes, meta_bytes) = crate::commands::extract::read_sav_file(path)?;

        let gamestate = crate::grouped::parse_document(&gamestate_bytes)
            .with_context(|| "Failed to parse gamestate")?;

        let meta = if let Some(meta_bytes) = meta_bytes {
            Some(
                crate::grouped::parse_document(&meta_bytes)
                    .with_context(|| "Failed to parse meta file")?,
            )
        } else {
            None
        };

        Ok(Self {
            gamestate,
            gamestate_bytes,
            meta,
        })
    }
}

/// Write a JSON line to an existing buffered writer.
fn write_response_to<W: Write, T: Serialize>(writer: &mut W, response: &T) -> io::Result<()> {
    serde_json::to_writer(&mut *writer, response)?;
    writer.write_all(b"\n")?;
    writer.flush()?;
    Ok(())
}

/// Write a JSON line to stdout (protocol output) using a buffered writer.
fn write_response<T: Serialize>(response: &T) -> io::Result<()> {
    let stdout = io::stdout();
    let mut writer = BufWriter::new(stdout.lock());
    write_response_to(&mut writer, response)
}

/// Write a stream entry directly to `writer` without cloning the value,
/// properly JSON-escaping the key via Serde.
fn write_stream_entry_to<W: Write>(writer: &mut W, key: &str, value: &Value) -> io::Result<()> {
    writer.write_all(br#"{"ok":true,"entry":{"key":"#)?;
    serde_json::to_writer(&mut *writer, key)?;
    writer.write_all(br#","value":"#)?;
    serde_json::to_writer(&mut *writer, value)?;
    writer.write_all(b"}}\n")?;
    writer.flush()?;
    Ok(())
}

/// Write a batch of stream entries directly to `writer` without cloning,
/// properly JSON-escaping each key via Serde.
fn write_stream_batch_to<W: Write>(writer: &mut W, entries: &[(&str, &Value)]) -> io::Result<()> {
    writer.write_all(br#"{"ok":true,"entries":["#)?;
    for (i, (key, value)) in entries.iter().enumerate() {
        if i > 0 {
            writer.write_all(b",")?;
        }
        writer.write_all(br#"{"key":"#)?;
        serde_json::to_writer(&mut *writer, key)?;
        writer.write_all(br#","value":"#)?;
        serde_json::to_writer(&mut *writer, value)?;
        writer.write_all(b"}")?;
    }
    writer.write_all(b"]}\n")?;
    writer.flush()?;
    Ok(())
}

/// Write an error response
fn write_error(error: &str, message: &str, exit_code: i32) -> io::Result<()> {
    write_response(&ErrorResponse::new(error, message, exit_code))
}

/// Borrowed serialization wrapper for `extract_sections` so both single-op and
/// multi-op paths avoid deep-cloning large parsed section subtrees and never
/// emit duplicate JSON keys when a section shares a header key name.
struct BorrowedExtractSections<'a> {
    parsed: &'a ParsedSave,
    sections: &'a [String],
}

impl Serialize for BorrowedExtractSections<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        let mut overrides_schema_version = false;
        let mut overrides_tool_version = false;
        let mut overrides_game = false;

        let mut unique_sections: Vec<&str> = Vec::with_capacity(self.sections.len());
        let mut seen: HashSet<&str> = HashSet::with_capacity(self.sections.len());
        for section in self.sections {
            let key = section.as_str();
            if !seen.insert(key) {
                continue;
            }
            if key == "meta" {
                if self.parsed.meta.is_some() {
                    unique_sections.push(key);
                }
            } else if self.parsed.gamestate.contains_key(key) {
                match key {
                    "schema_version" => overrides_schema_version = true,
                    "tool_version" => overrides_tool_version = true,
                    "game" => overrides_game = true,
                    _ => {}
                }
                unique_sections.push(key);
            }
        }

        let mut map = serializer.serialize_map(None)?;
        if !overrides_schema_version {
            map.serialize_entry("schema_version", &SCHEMA_VERSION)?;
        }
        if !overrides_tool_version {
            map.serialize_entry("tool_version", TOOL_VERSION)?;
        }
        if !overrides_game {
            map.serialize_entry("game", "stellaris")?;
        }
        for key in unique_sections {
            if key == "meta" {
                if let Some(ref meta) = self.parsed.meta {
                    map.serialize_entry("meta", meta)?;
                }
            } else if let Some(value) = self.parsed.gamestate.get(key) {
                map.serialize_entry(key, value)?;
            }
        }
        map.end()
    }
}

#[derive(Serialize)]
struct BorrowedSuccessResponse<T: Serialize> {
    ok: bool,
    data: T,
}

/// Serialize `extract_sections` directly from borrowed `&Value` references,
/// avoiding deep clones of large parsed sections.
fn write_extract_sections_to<W: Write>(
    writer: &mut W,
    parsed: &ParsedSave,
    sections: &[String],
) -> io::Result<()> {
    write_response_to(
        writer,
        &BorrowedSuccessResponse {
            ok: true,
            data: BorrowedExtractSections { parsed, sections },
        },
    )
}

/// Handle extract_sections operation
fn handle_extract_sections(parsed: &ParsedSave, sections: Vec<String>) -> io::Result<()> {
    let stdout = io::stdout();
    let mut writer = BufWriter::new(stdout.lock());
    write_extract_sections_to(&mut writer, parsed, &sections)
}

/// Handle iter_section operation (streaming) using a single stdout lock & buffer.
fn handle_iter_section(parsed: &ParsedSave, section: String, batch_size: usize) -> io::Result<()> {
    let stdout = io::stdout();
    let mut writer = BufWriter::new(stdout.lock());

    // Write stream header
    write_response_to(
        &mut writer,
        &SuccessResponse {
            ok: true,
            data: ResponseData::StreamHeader {
                stream: true,
                op: "iter_section".to_string(),
                section: section.clone(),
            },
        },
    )?;

    // Get section and iterate
    if let Some(Value::Object(map)) = parsed.gamestate.get(&section) {
        if batch_size <= 1 {
            // Single-entry mode (backward compatible)
            for (key, value) in map {
                write_stream_entry_to(&mut writer, key, value)?;
            }
        } else {
            // Batched mode - collect entries and write in batches
            let mut batch: Vec<(&str, &Value)> = Vec::with_capacity(batch_size);
            for (key, value) in map {
                batch.push((key.as_str(), value));
                if batch.len() >= batch_size {
                    write_stream_batch_to(&mut writer, &batch)?;
                    batch.clear();
                }
            }
            // Write remaining entries
            if !batch.is_empty() {
                write_stream_batch_to(&mut writer, &batch)?;
            }
        }
    }

    // Write done marker
    write_response_to(
        &mut writer,
        &SuccessResponse {
            ok: true,
            data: ResponseData::StreamDone {
                done: true,
                op: "iter_section".to_string(),
                section,
            },
        },
    )
}

/// Handle get_entry operation - fetch a single entry by section and key
fn handle_get_entry(parsed: &ParsedSave, section: String, key: String) -> io::Result<()> {
    // Get the section from gamestate
    if let Some(Value::Object(map)) = parsed.gamestate.get(&section) {
        if let Some(entry_value) = map.get(&key) {
            return write_response(&SuccessResponse {
                ok: true,
                data: ResponseData::SingleEntry {
                    entry: entry_value.clone(),
                    found: true,
                },
            });
        }
    }

    // Entry not found - return null with found=false
    write_response(&SuccessResponse {
        ok: true,
        data: ResponseData::SingleEntry {
            entry: Value::Null,
            found: false,
        },
    })
}

/// Handle get_entries operation - batch fetch multiple entries by keys with optional field projection
fn handle_get_entries(
    parsed: &ParsedSave,
    section: String,
    keys: Vec<String>,
    fields: Option<Vec<String>>,
) -> io::Result<()> {
    let mut entries: Vec<Value> = Vec::new();

    // Get the section from gamestate
    if let Some(Value::Object(map)) = parsed.gamestate.get(&section) {
        for key in &keys {
            if let Some(entry_value) = map.get(key) {
                // Apply field projection if specified
                let projected = if let Some(ref field_list) = fields {
                    if let Value::Object(entry_obj) = entry_value {
                        let mut projected_obj = Map::new();
                        projected_obj.insert("_key".to_string(), json!(key));
                        for field in field_list {
                            if let Some(field_value) = entry_obj.get(field) {
                                projected_obj.insert(field.clone(), field_value.clone());
                            }
                        }
                        Value::Object(projected_obj)
                    } else {
                        // Non-object entry (e.g., "none"), include as-is with key
                        let mut obj = Map::new();
                        obj.insert("_key".to_string(), json!(key));
                        obj.insert("_value".to_string(), entry_value.clone());
                        Value::Object(obj)
                    }
                } else {
                    // No projection - include full entry with key
                    let mut obj = Map::new();
                    obj.insert("_key".to_string(), json!(key));
                    obj.insert("_value".to_string(), entry_value.clone());
                    Value::Object(obj)
                };
                entries.push(projected);
            }
            // Note: keys that don't exist are silently skipped
        }
    }

    write_response(&SuccessResponse {
        ok: true,
        data: ResponseData::MultipleEntries { entries },
    })
}

/// Handle count_keys operation - traverse tree and count occurrences of specified keys
fn handle_count_keys(parsed: &ParsedSave, keys: Vec<String>) -> io::Result<()> {
    use std::collections::HashSet;

    let key_set: HashSet<&str> = keys.iter().map(|s| s.as_str()).collect();
    let mut counts: HashMap<String, usize> = keys.iter().map(|k| (k.clone(), 0)).collect();

    /// Recursively traverse a Value tree and count key occurrences
    fn traverse(value: &Value, key_set: &HashSet<&str>, counts: &mut HashMap<String, usize>) {
        match value {
            Value::Object(map) => {
                for (k, v) in map {
                    if key_set.contains(k.as_str()) {
                        *counts.get_mut(k.as_str()).unwrap() += 1;
                    }
                    traverse(v, key_set, counts);
                }
            }
            Value::Array(arr) => {
                for v in arr {
                    traverse(v, key_set, counts);
                }
            }
            _ => {}
        }
    }

    // Traverse all sections in the gamestate
    for section in parsed.gamestate.values() {
        traverse(section, &key_set, &mut counts);
    }

    write_response(&SuccessResponse {
        ok: true,
        data: ResponseData::KeyCounts { counts },
    })
}

/// Handle contains_tokens operation - Aho-Corasick scan for token presence
fn handle_contains_tokens(gamestate_bytes: &[u8], tokens: Vec<String>) -> io::Result<()> {
    let mut matches: HashMap<String, bool> = tokens.iter().map(|t| (t.clone(), false)).collect();

    if !tokens.is_empty() {
        let ac = AhoCorasick::new(&tokens).expect("Failed to build Aho-Corasick automaton");

        for mat in ac.find_iter(gamestate_bytes) {
            let pattern_idx = mat.pattern().as_usize();
            if pattern_idx < tokens.len() {
                matches.insert(tokens[pattern_idx].clone(), true);
            }
        }
    }

    write_response(&SuccessResponse {
        ok: true,
        data: ResponseData::TokenMatches { matches },
    })
}

/// Handle contains_kv operation - whitespace-insensitive key=value check in parsed tree
/// This traverses the JSON tree looking for keys with matching values, handling
/// both `key=value` and `key = value` formatting variations that regex struggles with.
fn check_kv_scalar(
    key: &str,
    value: &Value,
    target_values: &HashSet<String>,
    matches: &mut HashMap<String, bool>,
) {
    match value {
        Value::String(s) => {
            if target_values.contains(s.as_str()) {
                matches.insert(format!("{}={}", key, s), true);
            }
        }
        Value::Bool(b) => {
            let s = if *b { "yes" } else { "no" };
            if target_values.contains(s) {
                matches.insert(format!("{}={}", key, s), true);
            }
        }
        Value::Number(n) => {
            let num_str = n.to_string();
            if target_values.contains(&num_str) {
                matches.insert(format!("{}={}", key, num_str), true);
            }
        }
        _ => {}
    }
}

fn match_contains_kv(parsed: &ParsedSave, pairs: &[(String, String)]) -> HashMap<String, bool> {
    let mut key_to_values: HashMap<String, HashSet<String>> = HashMap::new();
    for (key, value) in pairs {
        key_to_values
            .entry(key.clone())
            .or_default()
            .insert(value.clone());
    }

    let mut matches: HashMap<String, bool> = pairs
        .iter()
        .map(|(k, v)| (format!("{}={}", k, v), false))
        .collect();

    fn check_kv_entry(
        k: &str,
        v: &Value,
        key_to_values: &HashMap<String, HashSet<String>>,
        matches: &mut HashMap<String, bool>,
    ) {
        if let Some(target_values) = key_to_values.get(k) {
            match v {
                // Grouped Clausewitz output stores both repeated keys (`k=a k=b`) and
                // scalar lists (`k={ a b }`) as JSON arrays, so check scalar elements.
                Value::Array(items) => {
                    for item in items {
                        check_kv_scalar(k, item, target_values, matches);
                    }
                }
                _ => check_kv_scalar(k, v, target_values, matches),
            }
        }
    }

    fn traverse(
        value: &Value,
        key_to_values: &HashMap<String, HashSet<String>>,
        matches: &mut HashMap<String, bool>,
    ) {
        match value {
            Value::Object(map) => {
                for (k, v) in map {
                    check_kv_entry(k.as_str(), v, key_to_values, matches);
                    traverse(v, key_to_values, matches);
                }
            }
            Value::Array(arr) => {
                for v in arr {
                    traverse(v, key_to_values, matches);
                }
            }
            _ => {}
        }
    }

    // Check top-level root assignments as well as nested sections.
    for (k, v) in &parsed.gamestate {
        check_kv_entry(k.as_str(), v, &key_to_values, &mut matches);
        traverse(v, &key_to_values, &mut matches);
    }

    matches
}

fn handle_contains_kv(parsed: &ParsedSave, pairs: Vec<(String, String)>) -> io::Result<()> {
    let matches = match_contains_kv(parsed, &pairs);
    write_response(&SuccessResponse {
        ok: true,
        data: ResponseData::KvMatches { matches },
    })
}

/// Handle get_country_summaries operation - return lightweight country projections
fn handle_get_country_summaries(parsed: &ParsedSave, fields: Vec<String>) -> io::Result<()> {
    let mut countries: Vec<Value> = Vec::new();

    // Get the country section from gamestate
    if let Some(Value::Object(country_map)) = parsed.gamestate.get("country") {
        for (country_id, country_data) in country_map {
            let mut summary = Map::new();
            summary.insert("id".to_string(), json!(country_id));

            // Extract only the requested fields
            if let Value::Object(country_obj) = country_data {
                for field in &fields {
                    if let Some(value) = country_obj.get(field) {
                        summary.insert(field.clone(), value.clone());
                    }
                }
            }

            countries.push(Value::Object(summary));
        }
    }

    write_response(&SuccessResponse {
        ok: true,
        data: ResponseData::CountrySummaries { countries },
    })
}

#[derive(Serialize)]
#[serde(untagged)]
enum MultiOpResult<'a> {
    ExtractSections { data: BorrowedExtractSections<'a> },
    Json(Value),
}

#[derive(Serialize)]
struct BorrowedMultiResults<'a> {
    results: Vec<MultiOpResult<'a>>,
}

/// Handle multi-op batch request - execute multiple operations in one request
/// to reduce IPC round-trip overhead.
///
/// Returns results in the same order as the input operations.
fn handle_multi_op(parsed: &ParsedSave, ops: Vec<MultiOp>) -> io::Result<()> {
    let mut results: Vec<MultiOpResult<'_>> = Vec::with_capacity(ops.len());

    for op in &ops {
        let result = match op {
            MultiOp::ExtractSections { sections } => MultiOpResult::ExtractSections {
                data: BorrowedExtractSections { parsed, sections },
            },
            MultiOp::GetEntry { section, key } => {
                if let Some(Value::Object(map)) = parsed.gamestate.get(section) {
                    if let Some(entry_value) = map.get(key) {
                        MultiOpResult::Json(json!({ "entry": entry_value, "found": true }))
                    } else {
                        MultiOpResult::Json(json!({ "entry": Value::Null, "found": false }))
                    }
                } else {
                    MultiOpResult::Json(json!({ "entry": Value::Null, "found": false }))
                }
            }
            MultiOp::GetEntries {
                section,
                keys,
                fields,
            } => {
                let mut entries: Vec<Value> = Vec::new();
                if let Some(Value::Object(map)) = parsed.gamestate.get(section) {
                    for key in keys {
                        if let Some(entry_value) = map.get(key) {
                            let projected = if let Some(ref field_list) = fields {
                                if let Value::Object(entry_obj) = entry_value {
                                    let mut projected_obj = Map::new();
                                    projected_obj.insert("_key".to_string(), json!(key));
                                    for field in field_list {
                                        if let Some(field_value) = entry_obj.get(field) {
                                            projected_obj
                                                .insert(field.clone(), field_value.clone());
                                        }
                                    }
                                    Value::Object(projected_obj)
                                } else {
                                    let mut obj = Map::new();
                                    obj.insert("_key".to_string(), json!(key));
                                    obj.insert("_value".to_string(), entry_value.clone());
                                    Value::Object(obj)
                                }
                            } else {
                                let mut obj = Map::new();
                                obj.insert("_key".to_string(), json!(key));
                                obj.insert("_value".to_string(), entry_value.clone());
                                Value::Object(obj)
                            };
                            entries.push(projected);
                        }
                    }
                }
                MultiOpResult::Json(json!({ "entries": entries }))
            }
            MultiOp::CountKeys { keys } => {
                use std::collections::HashSet;
                let key_set: HashSet<&str> = keys.iter().map(|s| s.as_str()).collect();
                let mut counts: HashMap<String, usize> =
                    keys.iter().map(|k| (k.clone(), 0)).collect();

                fn traverse(
                    value: &Value,
                    key_set: &HashSet<&str>,
                    counts: &mut HashMap<String, usize>,
                ) {
                    match value {
                        Value::Object(map) => {
                            for (k, v) in map {
                                if key_set.contains(k.as_str()) {
                                    *counts.get_mut(k.as_str()).unwrap() += 1;
                                }
                                traverse(v, key_set, counts);
                            }
                        }
                        Value::Array(arr) => {
                            for v in arr {
                                traverse(v, key_set, counts);
                            }
                        }
                        _ => {}
                    }
                }

                for section in parsed.gamestate.values() {
                    traverse(section, &key_set, &mut counts);
                }
                MultiOpResult::Json(json!({ "counts": counts }))
            }
            MultiOp::ContainsTokens { tokens } => {
                let mut matches: HashMap<String, bool> =
                    tokens.iter().map(|t| (t.clone(), false)).collect();
                if !tokens.is_empty() {
                    let ac =
                        AhoCorasick::new(tokens).expect("Failed to build Aho-Corasick automaton");
                    for mat in ac.find_iter(&parsed.gamestate_bytes) {
                        let pattern_idx = mat.pattern().as_usize();
                        if pattern_idx < tokens.len() {
                            matches.insert(tokens[pattern_idx].clone(), true);
                        }
                    }
                }
                MultiOpResult::Json(json!({ "matches": matches }))
            }
            MultiOp::ContainsKv { pairs } => {
                let matches = match_contains_kv(parsed, pairs);
                MultiOpResult::Json(json!({ "matches": matches }))
            }
            MultiOp::GetCountrySummaries { fields } => {
                let mut countries: Vec<Value> = Vec::new();
                if let Some(Value::Object(country_map)) = parsed.gamestate.get("country") {
                    for (country_id, country_data) in country_map {
                        let mut summary = Map::new();
                        summary.insert("id".to_string(), json!(country_id));
                        if let Value::Object(country_obj) = country_data {
                            for field in fields {
                                if let Some(value) = country_obj.get(field) {
                                    summary.insert(field.clone(), value.clone());
                                }
                            }
                        }
                        countries.push(Value::Object(summary));
                    }
                }
                MultiOpResult::Json(json!({ "countries": countries }))
            }
        };
        results.push(result);
    }

    write_response(&BorrowedSuccessResponse {
        ok: true,
        data: BorrowedMultiResults { results },
    })
}

fn classify_load_error(err: &anyhow::Error) -> (&'static str, i32) {
    let is_not_found = err
        .chain()
        .filter_map(|cause| cause.downcast_ref::<io::Error>())
        .any(|io_err| io_err.kind() == io::ErrorKind::NotFound);
    if is_not_found {
        ("FileNotFound", ErrorKind::FileNotFound.exit_code())
    } else {
        ("ParseError", ErrorKind::ParseError.exit_code())
    }
}

/// Main serve loop
pub fn run(path: &str) -> Result<()> {
    // Log startup to stderr (stdout is reserved for protocol)
    eprintln!(
        "[serve] Loading save file: {} (tool_version={})",
        path, TOOL_VERSION
    );

    // Load and parse the save file once
    let parsed = match ParsedSave::load(path) {
        Ok(p) => {
            eprintln!("[serve] Save loaded successfully, entering request loop");
            p
        }
        Err(e) => {
            // Write error response and exit directly (don't propagate to main error handler)
            let message = format!("{:#}", e);
            let (error_name, exit_code) = classify_load_error(&e);
            let _ = write_error(error_name, &message, exit_code);
            std::process::exit(exit_code);
        }
    };

    // Enter stdin read loop
    let stdin = io::stdin();
    let reader = stdin.lock();

    for line in reader.lines() {
        let line = match line {
            Ok(l) => l,
            Err(e) => {
                eprintln!("[serve] Error reading stdin: {}", e);
                break;
            }
        };

        // Empty line or EOF
        if line.is_empty() {
            continue;
        }

        // Parse the request
        let request: Request = match serde_json::from_str(&line) {
            Ok(r) => r,
            Err(e) => {
                let _ = write_error(
                    "InvalidRequest",
                    &format!("Failed to parse request: {}", e),
                    ErrorKind::InvalidArgument.exit_code(),
                );
                continue;
            }
        };

        // Handle the request
        let result = match request {
            Request::ExtractSections { sections } => handle_extract_sections(&parsed, sections),
            Request::IterSection {
                section,
                batch_size,
            } => handle_iter_section(&parsed, section, batch_size),
            Request::GetEntry { section, key } => handle_get_entry(&parsed, section, key),
            Request::GetEntries {
                section,
                keys,
                fields,
            } => handle_get_entries(&parsed, section, keys, fields),
            Request::CountKeys { keys } => handle_count_keys(&parsed, keys),
            Request::ContainsTokens { tokens } => {
                handle_contains_tokens(&parsed.gamestate_bytes, tokens)
            }
            Request::ContainsKv { pairs } => handle_contains_kv(&parsed, pairs),
            Request::GetCountrySummaries { fields } => {
                handle_get_country_summaries(&parsed, fields)
            }
            Request::Multi { ops } => handle_multi_op(&parsed, ops),
            Request::Close => {
                eprintln!("[serve] Received close request, shutting down");
                write_response(&SuccessResponse {
                    ok: true,
                    data: ResponseData::Closed { closed: true },
                })?;
                break;
            }
        };

        if let Err(e) = result {
            eprintln!("[serve] Error writing response: {}", e);
            break;
        }
    }

    eprintln!("[serve] Session ended");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_request_parsing() {
        let json = r#"{"op": "extract_sections", "sections": ["meta", "player"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::ExtractSections { sections } => {
                assert_eq!(sections, vec!["meta", "player"]);
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_iter_section_request() {
        let json = r#"{"op": "iter_section", "section": "country"}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::IterSection {
                section,
                batch_size,
            } => {
                assert_eq!(section, "country");
                assert_eq!(batch_size, 100); // Default batch size
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_iter_section_request_with_batch_size() {
        let json = r#"{"op": "iter_section", "section": "country", "batch_size": 50}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::IterSection {
                section,
                batch_size,
            } => {
                assert_eq!(section, "country");
                assert_eq!(batch_size, 50);
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_get_entry_request() {
        let json = r#"{"op": "get_entry", "section": "country", "key": "0"}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::GetEntry { section, key } => {
                assert_eq!(section, "country");
                assert_eq!(key, "0");
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_close_request() {
        let json = r#"{"op": "close"}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        assert!(matches!(req, Request::Close));
    }

    #[test]
    fn test_get_entries_request() {
        let json = r#"{"op": "get_entries", "section": "country", "keys": ["0", "1", "2"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::GetEntries {
                section,
                keys,
                fields,
            } => {
                assert_eq!(section, "country");
                assert_eq!(keys, vec!["0", "1", "2"]);
                assert!(fields.is_none());
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_get_entries_request_with_fields() {
        let json = r#"{"op": "get_entries", "section": "country", "keys": ["0"], "fields": ["name", "type"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::GetEntries {
                section,
                keys,
                fields,
            } => {
                assert_eq!(section, "country");
                assert_eq!(keys, vec!["0"]);
                assert_eq!(fields, Some(vec!["name".to_string(), "type".to_string()]));
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_count_keys_request() {
        let json = r#"{"op": "count_keys", "keys": ["name", "type", "flag"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::CountKeys { keys } => {
                assert_eq!(keys, vec!["name", "type", "flag"]);
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_error_response_serialization() {
        let err = ErrorResponse::new("SectionNotFound", "Section 'foo' not found", 2);
        let json = serde_json::to_string(&err).unwrap();
        assert!(json.contains(r#""ok":false"#));
        assert!(json.contains(r#""error":"SectionNotFound""#));
    }

    #[test]
    fn test_contains_tokens_request() {
        let json = r#"{"op": "contains_tokens", "tokens": ["country", "fleet", "xyz123"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::ContainsTokens { tokens } => {
                assert_eq!(tokens, vec!["country", "fleet", "xyz123"]);
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_get_country_summaries_request() {
        let json = r#"{"op": "get_country_summaries", "fields": ["name", "type", "flag"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::GetCountrySummaries { fields } => {
                assert_eq!(fields, vec!["name", "type", "flag"]);
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_contains_kv_request() {
        let json =
            r#"{"op": "contains_kv", "pairs": [["war_in_heaven", "yes"], ["version", "3"]]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::ContainsKv { pairs } => {
                assert_eq!(pairs.len(), 2);
                assert_eq!(pairs[0], ("war_in_heaven".to_string(), "yes".to_string()));
                assert_eq!(pairs[1], ("version".to_string(), "3".to_string()));
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_multi_op_request() {
        let json = r#"{"op": "multi", "ops": [{"op": "get_entry", "section": "country", "key": "0"}, {"op": "count_keys", "keys": ["name"]}]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::Multi { ops } => {
                assert_eq!(ops.len(), 2);
                match &ops[0] {
                    MultiOp::GetEntry { section, key } => {
                        assert_eq!(section, "country");
                        assert_eq!(key, "0");
                    }
                    _ => panic!("Wrong op type for first op"),
                }
                match &ops[1] {
                    MultiOp::CountKeys { keys } => {
                        assert_eq!(keys, &vec!["name"]);
                    }
                    _ => panic!("Wrong op type for second op"),
                }
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_multi_op_all_types() {
        // Test that all MultiOp variants can be parsed
        let json = r#"{"op": "multi", "ops": [
            {"op": "extract_sections", "sections": ["meta"]},
            {"op": "get_entry", "section": "country", "key": "0"},
            {"op": "get_entries", "section": "country", "keys": ["0", "1"]},
            {"op": "count_keys", "keys": ["name"]},
            {"op": "contains_tokens", "tokens": ["test"]},
            {"op": "contains_kv", "pairs": [["key", "value"]]},
            {"op": "get_country_summaries", "fields": ["name"]}
        ]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::Multi { ops } => {
                assert_eq!(ops.len(), 7);
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_stream_writers_escape_special_keys() {
        let tricky_key = "mod\"key\\with\nnewline";
        let val = json!({"count": 42});

        let mut single_buf = Vec::new();
        write_stream_entry_to(&mut single_buf, tricky_key, &val).unwrap();
        let single_parsed: Value = serde_json::from_slice(&single_buf).unwrap();
        assert_eq!(single_parsed["ok"], true);
        assert_eq!(single_parsed["entry"]["key"], tricky_key);
        assert_eq!(single_parsed["entry"]["value"]["count"], 42);

        let mut batch_buf = Vec::new();
        write_stream_batch_to(&mut batch_buf, &[(tricky_key, &val), ("plain", &json!(1))]).unwrap();
        let batch_parsed: Value = serde_json::from_slice(&batch_buf).unwrap();
        assert_eq!(batch_parsed["ok"], true);
        assert_eq!(batch_parsed["entries"][0]["key"], tricky_key);
        assert_eq!(batch_parsed["entries"][1]["key"], "plain");
    }

    #[test]
    fn test_contains_kv_matches_root_and_repeated_key_arrays() {
        let mut gamestate = HashMap::new();
        gamestate.insert("version".to_string(), json!("3"));
        gamestate.insert("root_flag".to_string(), json!([true, false]));
        gamestate.insert(
            "country".to_string(),
            json!({
                "0": {
                    "ethic": ["ethic_militarist", "ethic_materialist"],
                    "flag": [true, false],
                    "level": [1, 3]
                }
            }),
        );
        let parsed = ParsedSave {
            gamestate,
            gamestate_bytes: Vec::new(),
            meta: None,
        };
        let matches = match_contains_kv(
            &parsed,
            &[
                ("version".to_string(), "3".to_string()),
                ("root_flag".to_string(), "yes".to_string()),
                ("ethic".to_string(), "ethic_materialist".to_string()),
                ("ethic".to_string(), "ethic_pacifist".to_string()),
                ("flag".to_string(), "yes".to_string()),
                ("level".to_string(), "3".to_string()),
            ],
        );
        assert_eq!(matches.get("version=3"), Some(&true));
        assert_eq!(matches.get("root_flag=yes"), Some(&true));
        assert_eq!(matches.get("ethic=ethic_materialist"), Some(&true));
        assert_eq!(matches.get("ethic=ethic_pacifist"), Some(&false));
        assert_eq!(matches.get("flag=yes"), Some(&true));
        assert_eq!(matches.get("level=3"), Some(&true));
    }

    #[test]
    fn test_borrowed_extract_sections_matches_contract_and_avoids_duplicate_game_key() {
        let mut gamestate = HashMap::new();
        gamestate.insert("player".to_string(), json!([{"country": 0}]));
        gamestate.insert("game".to_string(), json!("custom"));
        let mut meta = HashMap::new();
        meta.insert("name".to_string(), json!("UNE"));
        let parsed = ParsedSave {
            gamestate,
            gamestate_bytes: Vec::new(),
            meta: Some(meta),
        };
        let mut buf = Vec::new();
        write_extract_sections_to(
            &mut buf,
            &parsed,
            &[
                "meta".to_string(),
                "player".to_string(),
                "player".to_string(),
                "game".to_string(),
            ],
        )
        .unwrap();
        let raw = String::from_utf8(buf.clone()).unwrap();
        assert_eq!(raw.matches("\"game\":").count(), 1);
        let resp: Value = serde_json::from_slice(&buf).unwrap();
        assert_eq!(resp["ok"], true);
        assert_eq!(resp["data"]["game"], "custom");
        assert_eq!(resp["data"]["meta"]["name"], "UNE");
        assert_eq!(resp["data"]["player"][0]["country"], 0);
    }

    #[test]
    fn test_classify_load_error_distinguishes_not_found_from_permission_denied() {
        let not_found = anyhow::Error::new(io::Error::new(io::ErrorKind::NotFound, "no such file"))
            .context("Failed to open file: missing.sav");
        assert_eq!(
            classify_load_error(&not_found),
            ("FileNotFound", ErrorKind::FileNotFound.exit_code())
        );

        let denied = anyhow::Error::new(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "permission denied",
        ))
        .context("Failed to open file: secret.sav");
        assert_eq!(
            classify_load_error(&denied),
            ("ParseError", ErrorKind::ParseError.exit_code())
        );
    }
}
