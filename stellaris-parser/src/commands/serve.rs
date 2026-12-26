//! Session mode server for the Stellaris parser.
//!
//! Loads and parses a save file once, then responds to JSON requests via stdin/stdout.
//! This eliminates re-parsing overhead when making multiple queries against the same save.

use crate::document::{find, Document, Loaded, Node};
use crate::error::{ErrorKind, SCHEMA_VERSION, TOOL_VERSION};
use aho_corasick::AhoCorasick;
use anyhow::{Context, Result};
use serde::ser::SerializeMap;
use serde::{Deserialize, Serialize, Serializer};
use serde_json::Value;
use std::borrow::Cow;
use std::collections::{BTreeMap, HashMap, HashSet};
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
        #[serde(default)]
        fields: Option<Vec<String>>,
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
struct SuccessResponse<T: Serialize> {
    ok: bool,
    #[serde(flatten)]
    data: T,
}

/// Response data variants
#[derive(Debug, Serialize)]
#[serde(untagged)]
enum ResponseData {
    StreamHeader {
        stream: bool,
        op: String,
        section: String,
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
struct ParsedSave<'t> {
    gamestate: Document<'t>,
    gamestate_bytes: &'t [u8], // Keep for token scanning with Aho-Corasick
    meta: Option<HashMap<String, Value>>,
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

/// Write a successful response.
fn write_success<W: Write, T: Serialize>(writer: &mut W, data: T) -> io::Result<()> {
    write_response_to(writer, &SuccessResponse { ok: true, data })
}

/// Write a stream entry directly to `writer` without cloning the value,
/// properly JSON-escaping the key via Serde.
fn write_stream_entry_to<W: Write, T: Serialize>(
    writer: &mut W,
    key: &str,
    value: &T,
) -> io::Result<()> {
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
fn write_stream_batch_to<W: Write, K: Serialize, T: Serialize>(
    writer: &mut W,
    entries: &[(K, T)],
) -> io::Result<()> {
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
struct BorrowedExtractSections<'r, 't> {
    parsed: &'r ParsedSave<'t>,
    sections: &'r [String],
}

impl Serialize for BorrowedExtractSections<'_, '_> {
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
            } else if self.parsed.gamestate.get(key).is_some() {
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

/// A streamed entry, reduced to the requested fields if it is a block
struct StreamedEntry<'r, 't> {
    entry: &'r Node<'t>,
    fields: Option<&'r [String]>,
}

impl Serialize for StreamedEntry<'_, '_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        match self
            .fields
            .and_then(|fields| Some((fields, self.entry.entries()?)))
        {
            Some((fields, values)) => {
                let mut projection = Projection::new();
                project(&mut projection, &values, fields);
                projection.serialize(serializer)
            }
            None => self.entry.serialize(serializer),
        }
    }
}

/// Handle iter_section operation (streaming).
fn handle_iter_section<W: Write>(
    writer: &mut W,
    parsed: &ParsedSave,
    section: String,
    batch_size: usize,
    fields: Option<&[String]>,
) -> io::Result<()> {
    // Write stream header
    write_response_to(
        writer,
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
    let entries = parsed.gamestate.section_entries(&section);
    for chunk in entries.chunks(batch_size.max(1)) {
        let batch: Vec<_> = chunk
            .iter()
            .map(|(key, entry)| (key, StreamedEntry { entry, fields }))
            .collect();
        match batch.as_slice() {
            // Single-entry mode (backward compatible)
            [(key, entry)] if batch_size <= 1 => write_stream_entry_to(writer, key, entry)?,
            _ => write_stream_batch_to(writer, &batch)?,
        }
    }

    // Write done marker
    write_response_to(
        writer,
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

/// The `get_entry` result
#[derive(Serialize)]
struct FoundEntry<'t> {
    entry: Option<Node<'t>>,
    found: bool,
}

/// Fetch a single entry by section and key
fn get_entry<'t>(parsed: &ParsedSave<'t>, section: &str, key: &str) -> FoundEntry<'t> {
    let entry = find(&parsed.gamestate.section_entries(section), key).cloned();
    FoundEntry {
        found: entry.is_some(),
        entry,
    }
}

/// A field of a projected entry
#[derive(Serialize)]
#[serde(untagged)]
enum Field<'r, 't> {
    Key(&'r str),
    Value(Node<'t>),
}

/// An entry reduced to some of its fields, sorted by name
type Projection<'r, 't> = BTreeMap<&'r str, Field<'r, 't>>;

/// The `get_entries` result
#[derive(Serialize)]
struct FoundEntries<'r, 't> {
    entries: Vec<Projection<'r, 't>>,
}

/// Batch fetch entries by key, with optional field projection. Keys that do not
/// exist are skipped.
fn get_entries<'r, 't>(
    parsed: &ParsedSave<'t>,
    section: &str,
    keys: &'r [String],
    fields: Option<&'r [String]>,
) -> FoundEntries<'r, 't> {
    let section = parsed.gamestate.section_entries(section);
    let mut entries = Vec::new();
    for key in keys {
        let Some(entry) = find(&section, key) else {
            continue;
        };
        let mut projection = Projection::from([("_key", Field::Key(key))]);
        match fields.and_then(|fields| Some((fields, entry.entries()?))) {
            Some((fields, values)) => project(&mut projection, &values, fields),
            // No projection, or not a block (e.g. "none"): the whole entry
            None => {
                projection.insert("_value", Field::Value(entry.clone()));
            }
        }
        entries.push(projection);
    }
    FoundEntries { entries }
}

/// Add the requested fields that an entry has to its projection
fn project<'r, 't>(
    projection: &mut Projection<'r, 't>,
    values: &[(Cow<'t, str>, Node<'t>)],
    fields: &'r [String],
) {
    for field in fields {
        if let Some(value) = find(values, field) {
            projection.insert(field, Field::Value(value.clone()));
        }
    }
}

/// Count occurrences of the specified keys throughout the gamestate
fn count_keys(parsed: &ParsedSave, keys: &[String]) -> HashMap<String, usize> {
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

    for (_, section) in parsed.gamestate.sections() {
        traverse(&section.to_value(), &key_set, &mut counts);
    }
    counts
}

/// Aho-Corasick scan for token presence
fn contains_tokens(gamestate_bytes: &[u8], tokens: &[String]) -> HashMap<String, bool> {
    let mut matches: HashMap<String, bool> = tokens.iter().map(|t| (t.clone(), false)).collect();

    if !tokens.is_empty() {
        let ac = AhoCorasick::new(tokens).expect("Failed to build Aho-Corasick automaton");

        for mat in ac.find_iter(gamestate_bytes) {
            let pattern_idx = mat.pattern().as_usize();
            if pattern_idx < tokens.len() {
                matches.insert(tokens[pattern_idx].clone(), true);
            }
        }
    }

    matches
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
    for (k, section) in parsed.gamestate.sections() {
        let v = section.to_value();
        check_kv_entry(k, &v, &key_to_values, &mut matches);
        traverse(&v, &key_to_values, &mut matches);
    }

    matches
}

/// The `get_country_summaries` result
#[derive(Serialize)]
struct CountrySummaries<'r, 't> {
    countries: Vec<Projection<'r, 't>>,
}

/// Return lightweight country projections
fn get_country_summaries<'r, 't>(
    countries: &'r [(Cow<'t, str>, Node<'t>)],
    fields: &'r [String],
) -> CountrySummaries<'r, 't> {
    let countries = countries
        .iter()
        .map(|(country_id, country)| {
            let mut summary = Projection::from([("id", Field::Key(country_id))]);
            if let Some(values) = country.entries() {
                project(&mut summary, &values, fields);
            }
            summary
        })
        .collect();
    CountrySummaries { countries }
}

/// The result of one operation in a multi-op request
#[derive(Serialize)]
#[serde(untagged)]
enum MultiOpResult<'r, 't> {
    ExtractSections {
        data: BorrowedExtractSections<'r, 't>,
    },
    Entry(FoundEntry<'t>),
    Entries(FoundEntries<'r, 't>),
    CountrySummaries(CountrySummaries<'r, 't>),
    Counts {
        counts: HashMap<String, usize>,
    },
    Matches {
        matches: HashMap<String, bool>,
    },
}

#[derive(Serialize)]
struct BorrowedMultiResults<'r, 't> {
    results: Vec<MultiOpResult<'r, 't>>,
}

/// Handle multi-op batch request - execute multiple operations in one request
/// to reduce IPC round-trip overhead.
///
/// Returns results in the same order as the input operations.
fn handle_multi_op<W: Write>(
    writer: &mut W,
    parsed: &ParsedSave,
    ops: Vec<MultiOp>,
) -> io::Result<()> {
    let countries = parsed.gamestate.section_entries("country");
    let results = ops
        .iter()
        .map(|op| match op {
            MultiOp::ExtractSections { sections } => MultiOpResult::ExtractSections {
                data: BorrowedExtractSections { parsed, sections },
            },
            MultiOp::GetEntry { section, key } => {
                MultiOpResult::Entry(get_entry(parsed, section, key))
            }
            MultiOp::GetEntries {
                section,
                keys,
                fields,
            } => MultiOpResult::Entries(get_entries(parsed, section, keys, fields.as_deref())),
            MultiOp::CountKeys { keys } => MultiOpResult::Counts {
                counts: count_keys(parsed, keys),
            },
            MultiOp::ContainsTokens { tokens } => MultiOpResult::Matches {
                matches: contains_tokens(parsed.gamestate_bytes, tokens),
            },
            MultiOp::ContainsKv { pairs } => MultiOpResult::Matches {
                matches: match_contains_kv(parsed, pairs),
            },
            MultiOp::GetCountrySummaries { fields } => {
                MultiOpResult::CountrySummaries(get_country_summaries(&countries, fields))
            }
        })
        .collect();

    write_response_to(
        writer,
        &BorrowedSuccessResponse {
            ok: true,
            data: BorrowedMultiResults { results },
        },
    )
}

/// Answer one request
fn handle_request<W: Write>(
    writer: &mut W,
    parsed: &ParsedSave,
    request: Request,
) -> io::Result<()> {
    match request {
        Request::ExtractSections { sections } => {
            write_extract_sections_to(writer, parsed, &sections)
        }
        Request::IterSection {
            section,
            batch_size,
            fields,
        } => handle_iter_section(writer, parsed, section, batch_size, fields.as_deref()),
        Request::GetEntry { section, key } => {
            write_success(writer, get_entry(parsed, &section, &key))
        }
        Request::GetEntries {
            section,
            keys,
            fields,
        } => write_success(
            writer,
            get_entries(parsed, &section, &keys, fields.as_deref()),
        ),
        Request::CountKeys { keys } => write_success(
            writer,
            ResponseData::KeyCounts {
                counts: count_keys(parsed, &keys),
            },
        ),
        Request::ContainsTokens { tokens } => write_success(
            writer,
            ResponseData::TokenMatches {
                matches: contains_tokens(parsed.gamestate_bytes, &tokens),
            },
        ),
        Request::ContainsKv { pairs } => write_success(
            writer,
            ResponseData::KvMatches {
                matches: match_contains_kv(parsed, &pairs),
            },
        ),
        Request::GetCountrySummaries { fields } => write_success(
            writer,
            get_country_summaries(&parsed.gamestate.section_entries("country"), &fields),
        ),
        Request::Multi { ops } => handle_multi_op(writer, parsed, ops),
        Request::Close => write_success(writer, ResponseData::Closed { closed: true }),
    }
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

/// Write a load error response and exit (don't propagate to main error handler)
fn exit_load_error(err: anyhow::Error) -> ! {
    let message = format!("{:#}", err);
    let (error_name, exit_code) = classify_load_error(&err);
    let _ = write_error(error_name, &message, exit_code);
    std::process::exit(exit_code);
}

/// Main serve loop
pub fn run(path: &str) -> Result<()> {
    // Log startup to stderr (stdout is reserved for protocol)
    eprintln!(
        "[serve] Loading save file: {} (tool_version={})",
        path, TOOL_VERSION
    );

    // Load and parse the save file once
    let (gamestate_bytes, meta_bytes) =
        crate::commands::extract::read_sav_file(path).unwrap_or_else(|e| exit_load_error(e));
    let gamestate = Loaded::new(&gamestate_bytes)
        .with_context(|| "Failed to parse gamestate")
        .unwrap_or_else(|e| exit_load_error(e));
    let meta = meta_bytes
        .map(|bytes| crate::grouped::parse_document(&bytes))
        .transpose()
        .with_context(|| "Failed to parse meta file")
        .unwrap_or_else(|e| exit_load_error(e));
    let parsed = ParsedSave {
        gamestate: gamestate.document(),
        gamestate_bytes: &gamestate_bytes,
        meta,
    };
    eprintln!("[serve] Save loaded successfully, entering request loop");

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

        let closing = matches!(request, Request::Close);
        if closing {
            eprintln!("[serve] Received close request, shutting down");
        }
        let result = handle_request(&mut BufWriter::new(io::stdout().lock()), &parsed, request);
        if closing {
            result?;
            break;
        }

        if let Err(e) = result {
            eprintln!("[serve] Error writing response: {}", e);
            break;
        }
    }

    eprintln!("[serve] Session ended");
    // The caller waits for this process to end. Exit now rather than free the save,
    // which the operating system does at once.
    std::process::exit(0);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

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
                fields,
            } => {
                assert_eq!(section, "country");
                assert_eq!(batch_size, 100); // Default batch size
                assert!(fields.is_none());
            }
            _ => panic!("Wrong request type"),
        }
    }

    #[test]
    fn test_iter_section_request_with_batch_size_and_fields() {
        let json =
            r#"{"op": "iter_section", "section": "country", "batch_size": 50, "fields": ["name"]}"#;
        let req: Request = serde_json::from_str(json).unwrap();
        match req {
            Request::IterSection {
                section,
                batch_size,
                fields,
            } => {
                assert_eq!(section, "country");
                assert_eq!(batch_size, 50);
                assert_eq!(fields, Some(vec!["name".to_string()]));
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
            gamestate: Document::from_parsed(&gamestate),
            gamestate_bytes: &[],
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
            gamestate: Document::from_parsed(&gamestate),
            gamestate_bytes: &[],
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

    /// All that a session answers about `parsed` for `requests`.
    fn answers(parsed: &ParsedSave, requests: &[Value]) -> Vec<String> {
        requests
            .iter()
            .map(|request| {
                let mut answer = Vec::new();
                let request = serde_json::from_value(request.clone()).unwrap();
                handle_request(&mut answer, parsed, request).unwrap();
                String::from_utf8(answer).unwrap()
            })
            .collect()
    }

    /// Every operation on every section, with its real keys and fields and unknown ones.
    /// One key for each count or match, so that the answers have a fixed order.
    fn requests_for(document: &Document) -> Vec<Value> {
        let mut sections: Vec<&str> = document.sections().map(|(name, _)| name).collect();
        sections.sort_unstable();
        sections.push("missing");
        let mut requests = vec![json!({"op": "extract_sections", "sections": sections})];
        let mut names: Vec<String> = sections.iter().map(|name| name.to_string()).collect();
        for section in &sections {
            let mut keys = vec!["missing".to_string()];
            let mut fields = vec!["missing".to_string()];
            for (key, entry) in document.section_entries(section).iter() {
                keys.push(key.to_string());
                for (field, _) in entry.entries().unwrap_or_default() {
                    fields.push(field.to_string());
                }
            }
            let some_fields = &fields[..fields.len().min(3)];
            let mut section_requests = vec![
                json!({"op": "get_entries", "section": section, "keys": keys}),
                json!({"op": "get_entries", "section": section, "keys": keys, "fields": fields}),
            ];
            for key in &keys {
                section_requests.push(json!({"op": "get_entry", "section": section, "key": key}));
            }
            requests.push(json!({"op": "multi", "ops": section_requests}));
            requests.append(&mut section_requests);
            for (batch_size, fields) in [(1, None), (2, Some(some_fields)), (100, Some(&fields))] {
                requests.push(json!({
                    "op": "iter_section", "section": section, "batch_size": batch_size, "fields": fields
                }));
            }
            requests.push(json!({"op": "get_country_summaries", "fields": fields}));
            names.append(&mut keys);
            names.append(&mut fields);
        }
        names.sort_unstable();
        names.dedup();
        for name in &names {
            requests.push(json!({"op": "count_keys", "keys": [name]}));
            requests.push(json!({"op": "contains_tokens", "tokens": [name]}));
            for value in ["a", "1", "yes", "none"] {
                requests.push(json!({"op": "contains_kv", "pairs": [[name, value]]}));
            }
        }
        requests
    }

    /// How a session holds a save after it loads.
    #[derive(Debug, PartialEq)]
    enum Load {
        /// Every section is parsed on demand.
        OnDemand,
        /// The save, or its end, was parsed.
        Parsed,
        Error,
    }

    /// Whether `actual` is `expected`, apart from empty blocks at the start of a list,
    /// which only `actual` may have.
    fn same_but_for_leading_empty_blocks(expected: &Value, actual: &Value) -> bool {
        let same = same_but_for_leading_empty_blocks;
        match (expected, actual) {
            (Value::Array(expected), Value::Array(actual)) => {
                let Some(extra) = actual.len().checked_sub(expected.len()) else {
                    return false;
                };
                let (extra, rest) = actual.split_at(extra);
                extra.iter().all(|item| *item == json!([]))
                    && expected.iter().zip(rest).all(|(a, b)| same(a, b))
            }
            (Value::Object(expected), Value::Object(actual)) => {
                expected.len() == actual.len()
                    && expected
                        .iter()
                        .zip(actual)
                        .all(|((key, a), (other, b))| key == other && same(a, b))
            }
            _ => expected == actual,
        }
    }

    fn assert_same_answer(expected: &str, actual: &str, context: &str) {
        if expected == actual {
            return;
        }
        let read = |text: &str| -> Vec<Value> {
            serde_json::Deserializer::from_str(text)
                .into_iter()
                .collect::<Result<_, _>>()
                .unwrap()
        };
        assert!(
            same_but_for_leading_empty_blocks(&json!(read(expected)), &json!(read(actual))),
            "{context}\nexpected {expected}\nactual   {actual}"
        );
    }

    /// Check that a save answers, or fails, like one parsed as a whole.
    fn load_like_full_parse(data: &[u8]) -> Load {
        let text = String::from_utf8_lossy(data);
        let (loaded, whole) = match (Loaded::new(data), Loaded::whole(data)) {
            (Ok(loaded), Ok(whole)) => (loaded, whole),
            (Err(actual), Err(expected)) => {
                assert_eq!(actual.to_string(), expected.to_string(), "{text}");
                return Load::Error;
            }
            (loaded, whole) => {
                panic!("{:?} instead of {:?}: {text}", loaded.err(), whole.err())
            }
        };
        let requests = requests_for(&whole.document());
        let session = |gamestate| ParsedSave {
            gamestate,
            gamestate_bytes: data,
            meta: None,
        };
        let expected = answers(&session(whole.document()), &requests);
        let actual = answers(&session(loaded.document()), &requests);
        for ((request, expected), actual) in requests.iter().zip(&expected).zip(&actual) {
            assert_same_answer(expected, actual, &format!("{request} on {text}"));
        }
        if loaded.is_on_demand() {
            Load::OnDemand
        } else {
            Load::Parsed
        }
    }

    const REGULAR_SAVES: &[&[u8]] = &[
        b"",
        b" \r\n\t",
        b"a=1",
        b"a = 1\r\nb\t=\t{ }",
        br#"version="Pegasus v4.4.6"
date="2350.01.01"
required_dlcs={ "Utopia" "Federations" }
player={ { name="p" country=0 } }
country={
	10={ name="Ten" ethos={ ethic="a" ethic="b" } }
	2={ list={ 1 2 3 } blocks={ { id=1 } { id=2 } } empty={} spaced={ } }
	2=none
	0={ p={ 1 } p={ 2 } p=none date="2200.01.01" on=yes "quoted key"="say \"hi\" } " }
	7="{ not a block }" 8={} 9={ { } } 11={ 1 2 }
}
intel={ { 14 { intel=10 stale={ } } } { 3 { intel=2 } } }
"country 2"={ "1 2"=-0.5 }
"#,
        b"flag=1 \"flag\"=2 country={ 0={ name=a } } flag={ a=1 } country={ 1={ name=b } }",
        br#"a={b="1"c={d="2"e="3"}f=g}h={{i=1}{i=2}}"#,
        br#"a="C:\\" b={ c="\\\"" d="\\" }"#,
        b"a={ {} } b={ {} {} } c={ {} 1 } d={ {} { e=1 } }",
        b"a={ { { { 1 } } } } b={ c={ d={ e={ f=1 } } } }",
        b"a={ city=\"M\xfcnchen\" b\xe9=\"\x80\" c=\"\x15Btext\x15!\" } \xe9=\xfc",
        "a={ name=\"Fédération 星海共同体\" clé=é }".as_bytes(),
        b"a={ b=\"# not a comment = { \" c=\"x\ny\" }",
        b"a={ hidden:trigger=x|y%z a.b=c/d-e 'f'=$g$ }",
        // Forms known from the game's saves
        b"nebula={ name=\"N1\" radius=30 } nebula={ name=\"N2\" } a=1 nebula={ name=\"N3\" }",
        b"flags={ met_country@16777216=62808000 a_b.c-d=62808024 } x={ @y=1 b={ @z 2 } }",
        b"date=\"-1.01.01\" a={ start=-1.01.01 b=\"-2500.12.30\" n=-9223372036854775808 }",
        b"\"a b\"={ \"\"=1 \"\"={ \"c\"=2 } } \"\"=x",
        b"a={ name=\"The \\\"Great\\\" { Empire = \" b=\"C:\\\\\" }",
        b"a={ b=c?d e=f;g h=i\"j\"k l=\\m }",
    ];

    /// Values that only the full parser can read, each in one section.
    const IRREGULAR_SECTIONS: &[&[u8]] = &[
        // Lists and blocks with parts of the other
        b"z={ a=1 2 3 }",
        b"z={ {} a=1 }",
        b"z={ { a=1 } {} 2 b }  y={ 1={ a=1 } 2={ a={ b=2 } 3 } 4={ c={ d=4 5 } } }",
        // Fields without a key or value, seen in the game's saves
        b"country={ 0={ flags={ =64218240 } a=1 } 1={ flags={ a=1 =64218240 } } }",
        b"a={ { key=subject value=c } { key= value=c } }",
        // Unescaped quotes in a name
        b"country={ 0={ name=\"\"X\"\" } 1={ name=\"X\" Y\" } 2={ a=\"b\" } }",
        // Headers and empty blocks between fields
        b"a={ b=hsv { 1 2 } 1={ color=rgb { 1 2 3 } c=1 } 2={ rgb { c=1 } } }",
        b"a={ b=1 {} c=2 }",
        b"a={ {} b=1 } a={ 0={ {} {} c=1 } }",
        // Operators, comments and other script syntax
        b"a={ b>1 c<=2 e?=4 f==5 }",
        b"a={ 0={ b<1 } 1={ c=1 } }",
        b"a={ # }\n b=1 }",
        b"a={ # \"\n 0={ b=1 # {\r\n c=2 } }",
        b"a={ b=1; c=2 ;\"d\"=3 ; }",
    ];

    /// Saves where the end of a section is not certain.
    const UNCERTAIN_SAVES: &[&[u8]] = &[
        b"a=1 2 b=3",
        b"a=rgb { 1 2 3 }",
        b"a=1 nebula={ b=1 } nebula=rgb { 1 2 3 } c=1",
        b"a=b {} c=1",
        b"a={ b=1 } } c=1",
        b"a={ b=1 }\n;\n",
        b"a={ b=1 } {} c=2",
        b"a={ b={ c=1 }",
        b"a==b",
        b"a{ b=1 }",
        b"# comment\na=1",
        b"a=1#}",
        b"@x=1 a=@x b=@[ x + 1 ]",
        b"a={ [[skill] b=1 ] }",
        b"a={ b=x!yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy }",
        b"a={ b=x!y c!=1 }",
        b"a={ b=x\x0by\x0c }",
        b"a=1;b=2;",
        b"a",
        b"=a",
        b"a=!b",
        b"a=b\x0bc=d",
        b"a={ b=1 }\0\0\0",
        b"a=b\"c d\"",
        b"\xef\xbb\xbfa=1",
        b"\xef\xbb\xbf=1",
        b"a={ b=1 } \xef\xbb\xbfc=1",
        b"a={ \xef\xbb\xbfb=1 c={ \xef\xbb\xbf 2 } }",
        b"a={ b=1 ] c=2",
    ];

    /// Saves that the full parser refuses.
    const DAMAGED_SAVES: &[&[u8]] = &[
        b"a={ b=1 c={",
        b"a={ b=\"x } c=1",
        b"a=\"x\\\"",
        b"a={ b= }",
        b"a={ b=1 \"c\" {} d={ e= } }",
        b"a={ \"b\"=\"c\" { d=1 } }",
        b"a=",
        b"{ a=1 }",
        // A field after other content of a list
        b"z={ 1 2 a=3 }",
        b"z={ { b=1 } a=1 }",
        b"country={ 0={ flags={ a=1 =64218240 b=2 } } }",
        b"species_db={ 174={ name=x } =175 176={ name=y } }",
        b"a={ b={ c=1 }= 100000 d=100000 }",
        b"country={ 0={ name=\"The \"Great\" Empire\" a=1 } }",
        b"a={ g ?= 5 }",
    ];

    #[test]
    fn regular_saves_are_read_on_demand_with_the_same_answers() {
        for data in REGULAR_SAVES {
            let text = String::from_utf8_lossy(data);
            assert!(
                crate::scan::fields(data).0.iter().all(|f| f.plain),
                "{text}"
            );
            assert_eq!(load_like_full_parse(data), Load::OnDemand, "{text}");
        }
    }

    /// The text alone, and before, between and after regular sections.
    fn places(data: &[u8]) -> [Vec<u8>; 4] {
        let section = b"\ncountry={ 0={ name=\"x\" } }\n";
        [
            data.to_vec(),
            [data, section].concat(),
            [section, data].concat(),
            [section, data, section].concat(),
        ]
    }

    #[test]
    fn irregular_sections_do_not_stop_reading_on_demand() {
        for data in IRREGULAR_SECTIONS {
            for data in places(data) {
                let text = String::from_utf8_lossy(&data);
                assert!(
                    crate::scan::fields(&data).0.iter().any(|f| !f.plain),
                    "{text}"
                );
                assert_eq!(load_like_full_parse(&data), Load::OnDemand, "{text}");
            }
        }
    }

    #[test]
    fn saves_with_uncertain_sections_have_the_same_answers_or_error() {
        for data in UNCERTAIN_SAVES {
            for data in places(data) {
                let text = String::from_utf8_lossy(&data);
                assert_ne!(load_like_full_parse(&data), Load::OnDemand, "{text}");
            }
        }
    }

    #[test]
    fn sections_before_an_uncertain_one_stay_on_demand() {
        let (sections, rest) = crate::scan::fields(b"a={ 1 } b=2 c=rgb { 3 } d=4");
        assert_eq!(sections.len(), 2);
        assert_eq!(rest, b"c=rgb { 3 } d=4");
    }

    #[test]
    fn damaged_saves_have_the_same_error() {
        for data in DAMAGED_SAVES {
            let after = [b"country={ 0={ name=\"x\" } }\n", *data].concat();
            for data in [data, after.as_slice()] {
                let text = String::from_utf8_lossy(data);
                assert_eq!(load_like_full_parse(data), Load::Error, "{text}");
            }
        }
    }

    #[test]
    fn truncated_saves_have_the_same_answers_or_error() {
        for data in [REGULAR_SAVES, IRREGULAR_SECTIONS, UNCERTAIN_SAVES].concat() {
            for end in 0..data.len() {
                load_like_full_parse(&data[..end]);
            }
        }
    }

    /// Small deterministic generator (xorshift), so that a failure can be repeated.
    struct Random(u64);

    impl Random {
        fn below(&mut self, limit: usize) -> usize {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            (self.0 % limit as u64) as usize
        }

        fn pick<'a>(&mut self, items: &[&'a [u8]]) -> &'a [u8] {
            items[self.below(items.len())]
        }

        fn scalar(&mut self, out: &mut Vec<u8>) {
            out.extend(self.pick(&[
                b"a",
                b"b",
                b"1",
                b"yes",
                b"none",
                b"-0.5",
                b"2200.01.01",
                b"\"\"",
                b"\"a\"",
                b"\"x { y\"",
                b"\"q\\\"} \"",
                b"\"trailing \"",
                b"\"\\\\\"",
                b"\xc3\xa9",
                b"\"\xe9\"",
            ]));
        }

        fn space(&mut self, out: &mut Vec<u8>) {
            out.extend(self.pick(&[b" ", b"\n", b"\t", b"\r\n", b"  "]));
        }

        fn value(&mut self, out: &mut Vec<u8>, depth: usize) {
            let kind = if depth == 0 { 0 } else { self.below(4) };
            match kind {
                0 | 1 => self.scalar(out),
                2 => {
                    out.push(b'{');
                    for _ in 0..self.below(4) {
                        self.space(out);
                        self.value(out, depth - 1);
                    }
                    self.space(out);
                    out.push(b'}');
                }
                _ => {
                    out.push(b'{');
                    for _ in 0..self.below(5) {
                        self.space(out);
                        self.scalar(out);
                        out.push(b'=');
                        self.value(out, depth - 1);
                    }
                    self.space(out);
                    out.push(b'}');
                }
            }
        }
    }

    #[test]
    fn random_saves_have_the_same_answers_or_error() {
        let mut random = Random(0x5eed_1234_5678_9abc);
        let mut on_demand = 0;
        let mut parsed = 0;
        let mut errors = 0;
        for _ in 0..1000 {
            let mut save = Vec::new();
            for section in [&b"country"[..], b"a", b"country", b"fleet"] {
                save.extend(section);
                save.push(b'=');
                random.value(&mut save, 4);
                random.space(&mut save);
            }
            assert_eq!(load_like_full_parse(&save), Load::OnDemand);

            // Damage it in up to three places.
            for _ in 0..=random.below(3) {
                let at = random.below(save.len());
                let bytes = random.pick(&[
                    b"{",
                    b"}",
                    b"=",
                    b"\"",
                    b"\\",
                    b" ",
                    b"#",
                    b"<",
                    b"!",
                    b"?",
                    b"[",
                    b"]",
                    b"@",
                    b";",
                    b"\0",
                    b"\x0b",
                    b"\xef\xbb\xbf",
                    b"\xff",
                    b"a",
                    b" {} ",
                    b"a=",
                    b" 1 ",
                    b" =1 ",
                    b"#}\n",
                    b" rgb { 1 } ",
                    b"\"\"",
                    b" a=1 2 ",
                ]);
                let removed = random.below(3).min(save.len() - at);
                save.splice(at..at + removed, bytes.iter().copied());
            }
            match load_like_full_parse(&save) {
                Load::OnDemand => on_demand += 1,
                Load::Parsed => parsed += 1,
                Load::Error => errors += 1,
            }
        }
        // Every path was exercised after the damage.
        assert!(
            on_demand > 200 && parsed > 100 && errors > 50,
            "{on_demand} {parsed} {errors}"
        );
    }
}
