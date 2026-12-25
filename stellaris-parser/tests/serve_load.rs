//! A session reads sections on demand, but a damaged save has to fail when it is
//! loaded, with the error of the commands that parse the whole save.

use serde_json::{json, Value};
use std::io::{Cursor, Write};
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipWriter};

const GAMESTATE: &[u8] = br#"version="Pegasus v4.4.6"
country={ 0={ name="A" ethos={ ethic="x" ethic="y" } } 1=none }
fleet={ 5={ ships={ 1 2 3 } } }
"#;

fn save(gamestate: &[u8], method: CompressionMethod) -> Vec<u8> {
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    let options = SimpleFileOptions::default().compression_method(method);
    zip.start_file("gamestate", options).unwrap();
    zip.write_all(gamestate).unwrap();
    zip.start_file("meta", options).unwrap();
    zip.write_all(b"name=\"A\"").unwrap();
    zip.finish().unwrap().into_inner()
}

struct SaveFile(PathBuf);

impl SaveFile {
    fn new(test: &str, content: &[u8]) -> Self {
        let name = format!("stellaris_serve_{}_{test}.sav", std::process::id());
        let path = std::env::temp_dir().join(name);
        std::fs::write(&path, content).unwrap();
        Self(path)
    }

    fn parser(&self, before: &[&str], after: &[&str], input: &[u8]) -> Output {
        let mut child = Command::new(env!("CARGO_BIN_EXE_stellaris-parser"))
            .args(before)
            .arg(&self.0)
            .args(after)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        // A session that fails to load does not read its input.
        let _ = child.stdin.take().unwrap().write_all(input);
        child.wait_with_output().unwrap()
    }

    /// The first answer of a session and its exit code.
    fn serve(&self) -> (Value, Option<i32>) {
        let request = b"{\"op\":\"extract_sections\",\"sections\":[\"country\",\"meta\"]}\n";
        let output = self.parser(&["serve", "--path"], &[], request);
        let line = output.stdout.split(|byte| *byte == b'\n').next().unwrap();
        (serde_json::from_slice(line).unwrap(), output.status.code())
    }

    /// The result of a command that always parses the whole save.
    fn extract(&self) -> (Output, Option<i32>) {
        let output = self.parser(&["extract-save"], &["--sections", "country,meta"], b"");
        let code = output.status.code();
        (output, code)
    }

    /// Check that a session fails to load exactly when the full parse fails, with the
    /// same error, and return whether it does.
    fn fails_like_full_parse(&self) -> bool {
        let (answer, code) = self.serve();
        let (expected, expected_code) = self.extract();
        assert_eq!(code, expected_code, "{answer}");
        if code == Some(0) {
            let expected: Value = serde_json::from_slice(&expected.stdout).unwrap();
            assert_eq!(answer, json!({"ok": true, "data": expected}));
            return false;
        }
        let expected: Value = serde_json::from_slice(&expected.stderr).unwrap();
        assert_eq!(answer["ok"], false);
        for field in ["error", "message", "schema_version", "tool_version"] {
            assert_eq!(answer[field], expected[field]);
        }
        true
    }
}

impl Drop for SaveFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

#[test]
fn a_damaged_section_fails_the_load_even_if_it_is_not_requested() {
    let stored = CompressionMethod::Stored;
    assert!(!SaveFile::new("intact", &save(GAMESTATE, stored)).fails_like_full_parse());
    for (index, damage) in [
        &b"war={ 1={ name= } }"[..],
        b"war={ 1={ name=\"x } }",
        b"war={ 1={ 2={ 3=4 }",
        b"war",
    ]
    .iter()
    .enumerate()
    {
        let content = save(&[GAMESTATE, damage].concat(), stored);
        let file = SaveFile::new(&format!("damage_{index}"), &content);
        assert!(file.fails_like_full_parse());
        assert_eq!(file.serve().0["error"], "ParseError");
    }
}

#[test]
fn an_irregular_section_loads_with_the_same_answer() {
    let stored = CompressionMethod::Stored;
    for (index, irregular) in [
        &b"country={ 2={ flags={ =64218240 } color=rgb { 1 2 3 } } }"[..],
        b"war={ 1={ a=1 2 } }",
        b"war=rgb { 1 2 3 }",
        b"# comment",
    ]
    .iter()
    .enumerate()
    {
        let content = save(&[GAMESTATE, irregular, b"\nend=1"].concat(), stored);
        let file = SaveFile::new(&format!("irregular_{index}"), &content);
        assert!(!file.fails_like_full_parse());
    }
}

#[test]
fn truncated_gamestates_load_or_fail_like_the_full_parse() {
    let failures = (0..GAMESTATE.len())
        .step_by(5)
        .filter(|end| {
            let content = save(&GAMESTATE[..*end], CompressionMethod::Stored);
            SaveFile::new(&format!("cut_{end}"), &content).fails_like_full_parse()
        })
        .count();
    assert!(failures > 10, "{failures}");
}

#[test]
fn corrupt_archives_fail_like_the_full_parse() {
    let archive = save(GAMESTATE, CompressionMethod::Deflated);
    for end in (0..archive.len()).step_by(17) {
        assert!(SaveFile::new(&format!("zip_{end}"), &archive[..end]).fails_like_full_parse());
    }
    let mut failures = 0;
    for at in (0..archive.len()).step_by(7) {
        let mut corrupt = archive.clone();
        corrupt[at] ^= 0x55;
        let file = SaveFile::new(&format!("flip_{at}"), &corrupt);
        failures += usize::from(file.fails_like_full_parse());
    }
    assert!(failures > 10, "{failures}");
}
