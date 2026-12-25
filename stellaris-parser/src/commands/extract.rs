use crate::document::Loaded;
use crate::error::{exit_with_error, ErrorKind, SCHEMA_VERSION, TOOL_VERSION};
use anyhow::{bail, Context, Result};
use serde_json::{json, Map, Value};
use std::fs::File;
use std::io::{BufWriter, Read, Write};
use zip::read::ZipFile;
use zip::ZipArchive;

/// Maximum uncompressed size allowed for the `meta` entry (4 MiB).
pub const MAX_META_BYTES: u64 = 4 * 1024 * 1024;
/// Maximum uncompressed size allowed for the `gamestate` entry (512 MiB).
pub const MAX_GAMESTATE_BYTES: u64 = 512 * 1024 * 1024;

/// Read a ZIP entry with both declared-size and streamed byte limits.
fn read_zip_entry_limited(entry: &mut ZipFile<'_>, name: &str, max_bytes: u64) -> Result<Vec<u8>> {
    if entry.size() > max_bytes {
        bail!(
            "Save {} exceeds maximum allowed size ({} bytes)",
            name,
            max_bytes
        );
    }
    let mut content = Vec::new();
    entry.take(max_bytes + 1).read_to_end(&mut content)?;
    if content.len() as u64 > max_bytes {
        bail!(
            "Save {} exceeds maximum allowed size ({} bytes)",
            name,
            max_bytes
        );
    }
    Ok(content)
}

/// Run extraction on a .sav file (ZIP archive containing gamestate and meta)
pub fn run_save(path: &str, sections: &str, schema_version: &str, output: &str) -> Result<()> {
    // Validate schema version
    validate_schema_version(schema_version);

    let section_list: Vec<&str> = sections.split(',').map(|s| s.trim()).collect();

    // Read the .sav file (ZIP archive)
    let file = File::open(path).with_context(|| format!("Failed to open file: {}", path))?;
    let mut archive = ZipArchive::new(file).with_context(|| "Failed to read ZIP archive")?;

    // Extract gamestate content with size guard
    let gamestate_content = {
        let mut gamestate_file = archive
            .by_name("gamestate")
            .with_context(|| "No gamestate file in archive")?;
        read_zip_entry_limited(&mut gamestate_file, "gamestate", MAX_GAMESTATE_BYTES)?
    };

    // Extract meta content if requested, with size guard
    let meta_content = if section_list.contains(&"meta") {
        let mut meta_file = archive
            .by_name("meta")
            .with_context(|| "No meta file in archive")?;
        Some(read_zip_entry_limited(
            &mut meta_file,
            "meta",
            MAX_META_BYTES,
        )?)
    } else {
        None
    };

    // Parse and extract sections
    let result = extract_sections(&gamestate_content, meta_content.as_deref(), &section_list)?;

    // Output
    write_output(&result, output)?;

    Ok(())
}

/// Run extraction on an already-extracted gamestate file (debug command)
pub fn run_gamestate(path: &str, sections: &str, schema_version: &str, output: &str) -> Result<()> {
    // Validate schema version
    validate_schema_version(schema_version);

    let section_list: Vec<&str> = sections.split(',').map(|s| s.trim()).collect();

    // Read the raw gamestate file with size guard
    let file = File::open(path).with_context(|| format!("Failed to open file: {}", path))?;
    let mut content = Vec::new();
    file.take(MAX_GAMESTATE_BYTES + 1)
        .read_to_end(&mut content)?;
    if content.len() as u64 > MAX_GAMESTATE_BYTES {
        bail!(
            "Save gamestate exceeds maximum allowed size ({} bytes)",
            MAX_GAMESTATE_BYTES
        );
    }

    // Parse and extract sections
    let result = extract_sections(&content, None, &section_list)?;

    // Output
    write_output(&result, output)?;

    Ok(())
}

fn extract_sections(gamestate: &[u8], meta: Option<&[u8]>, sections: &[&str]) -> Result<Value> {
    let mut result = Map::new();
    result.insert("schema_version".to_string(), json!(SCHEMA_VERSION));
    result.insert("tool_version".to_string(), json!(TOOL_VERSION));
    result.insert("game".to_string(), json!("stellaris"));

    // Read the same way as a session (see crate::document)
    let loaded = Loaded::new(gamestate).with_context(|| "Failed to parse gamestate")?;
    let document = loaded.document();

    // Extract requested sections from gamestate
    for section in sections {
        if *section == "meta" {
            if let Some(meta_bytes) = meta {
                let meta_parsed = crate::grouped::parse_document(meta_bytes)
                    .with_context(|| "Failed to parse meta file")?;
                result.insert("meta".to_string(), json!(meta_parsed));
            }
        } else if let Some(value) = document.get(section) {
            result.insert(section.to_string(), value.to_value());
        }
    }

    Ok(Value::Object(result))
}

fn write_output(result: &Value, output: &str) -> Result<()> {
    let json_str = serde_json::to_string_pretty(result)?;

    if output == "-" {
        println!("{}", json_str);
    } else {
        let file = File::create(output)?;
        let mut writer = BufWriter::new(file);
        writer.write_all(json_str.as_bytes())?;
    }

    Ok(())
}

/// Validate schema version or exit with error
fn validate_schema_version(schema_version: &str) {
    match schema_version.parse::<u32>() {
        Ok(v) if v == SCHEMA_VERSION => {}
        Ok(v) => {
            exit_with_error(
                ErrorKind::InvalidArgument,
                &format!(
                    "Requested schema version {} is not supported. Supported: {}",
                    v, SCHEMA_VERSION
                ),
            );
        }
        Err(_) => {
            exit_with_error(
                ErrorKind::InvalidArgument,
                &format!("Invalid schema version: {}", schema_version),
            );
        }
    }
}

/// Read gamestate and optionally meta from a .sav ZIP archive
pub fn read_sav_file(path: &str) -> Result<(Vec<u8>, Option<Vec<u8>>)> {
    let file = File::open(path).with_context(|| format!("Failed to open file: {}", path))?;
    let mut archive = ZipArchive::new(file).with_context(|| "Failed to read ZIP archive")?;

    // Extract gamestate content with size guard
    let gamestate_content = {
        let mut gamestate_file = archive
            .by_name("gamestate")
            .with_context(|| "No gamestate file in archive")?;
        read_zip_entry_limited(&mut gamestate_file, "gamestate", MAX_GAMESTATE_BYTES)?
    };

    // Try to extract meta content (may not always need it)
    let meta_content = match archive.by_name("meta") {
        Ok(mut meta_file) => Some(read_zip_entry_limited(
            &mut meta_file,
            "meta",
            MAX_META_BYTES,
        )?),
        Err(_) => None,
    };

    Ok((gamestate_content, meta_content))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    #[test]
    fn test_schema_version_validation() {
        // Schema version 1 should be valid
        assert_eq!(SCHEMA_VERSION, 1);
    }

    #[test]
    fn test_sav_reading_file_structure() {
        // Test that we can detect ZIP structure from a .sav file
        // This test uses the actual test_save.sav if available
        let test_path = "../test_save.sav";
        if Path::new(test_path).exists() {
            let result = read_sav_file(test_path);
            assert!(
                result.is_ok(),
                "Should be able to read test_save.sav as ZIP"
            );
            let (gamestate, meta) = result.unwrap();
            assert!(!gamestate.is_empty(), "Gamestate should not be empty");
            assert!(meta.is_some(), "Meta should be present in test save");
            assert!(
                !meta.as_ref().unwrap().is_empty(),
                "Meta should not be empty"
            );
        }
    }

    #[test]
    fn test_sav_reading_nonexistent_file() {
        // Test that nonexistent files return proper error
        let result = read_sav_file("nonexistent.sav");
        assert!(result.is_err(), "Should fail for nonexistent file");
        let err_msg = format!("{:#}", result.unwrap_err());
        assert!(
            err_msg.contains("Failed to open file"),
            "Error should mention file open failure"
        );
    }

    #[test]
    fn test_sav_reading_rejects_oversized_meta() {
        use zip::write::SimpleFileOptions;
        use zip::ZipWriter;

        let tmp = std::env::temp_dir().join(format!(
            "stellaris_oversized_meta_{}.sav",
            std::process::id()
        ));
        {
            let file = File::create(&tmp).unwrap();
            let mut zip = ZipWriter::new(file);
            let options =
                SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated);
            zip.start_file("gamestate", options).unwrap();
            zip.write_all(b"name=\"Test\"\n").unwrap();
            zip.start_file("meta", options).unwrap();
            let oversized = vec![b'a'; (MAX_META_BYTES as usize) + 1];
            zip.write_all(&oversized).unwrap();
            zip.finish().unwrap();
        }
        let result = read_sav_file(tmp.to_str().unwrap());
        let _ = std::fs::remove_file(&tmp);
        assert!(result.is_err(), "Oversized meta entry must be rejected");
        let err_msg = format!("{:#}", result.unwrap_err());
        assert!(
            err_msg.contains("exceeds maximum allowed size"),
            "Unexpected error: {}",
            err_msg
        );
    }
}
