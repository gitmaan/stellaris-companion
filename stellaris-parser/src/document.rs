//! Read a save without copying it.
//!
//! A session asks for a fraction of a save, while a JSON tree or even the parser's
//! tape of the whole save takes several times the memory of its text. A [`Document`]
//! finds where each section is and parses a value only when a request needs it. If it
//! is not certain where a section ends, the save is parsed from there on when it is
//! loaded, or as a whole, and read from its tape. All give the same result as
//! [`crate::grouped::parse_document`]: repeated keys become a list in save order and
//! keys are sorted. The one difference is that plain syntax keeps the empty blocks at
//! the start of a list, which the full parser skips (see [`scan::value_tokens`]).

use std::borrow::Cow;
use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;

use jomini::{Encoding, TextTape, TextToken};
use serde::ser::{Error, Serialize, SerializeMap, SerializeSeq, Serializer};
use serde_json::{Map, Value};

use crate::grouped::{parse_document, parse_tape, SaveEncoding};
use crate::scan::{self, Field};

/// Whether every value on the tape is plain text, a list or a block.
///
/// Operators other than `=`, lists that turn into blocks and script parameters do
/// not belong in a save. A document with any of them is left to `parse_document`,
/// which decides what is an error.
pub fn is_plain(tokens: &[TextToken]) -> bool {
    tokens.iter().enumerate().all(|(index, token)| match token {
        TextToken::Quoted(_)
        | TextToken::Unquoted(_)
        | TextToken::Array { .. }
        | TextToken::Object { .. }
        | TextToken::End(_) => true,
        TextToken::Header(_) => matches!(
            tokens.get(index + 1),
            Some(TextToken::Array { .. } | TextToken::Object { .. })
        ),
        _ => false,
    })
}

/// The entries of a block, sorted by key.
type Entries<'t> = Vec<(Cow<'t, str>, Node<'t>)>;

/// One value in a document.
#[derive(Clone)]
pub enum Node<'t> {
    /// A field that is not parsed yet.
    Text(Field<'t>),
    /// The value that starts at this index of a plain tape.
    Token(&'t [TextToken<'t>], usize),
    /// The values of a repeated key, in save order.
    Repeated(Vec<Node<'t>>),
    /// A value of a document that was parsed in full.
    Parsed(&'t Value),
    /// A value from a field with unusual syntax, parsed for a request.
    Owned(Rc<Value>),
}

/// The index after the list or block that opens at `index`, or after a scalar.
fn after(tokens: &[TextToken], index: usize) -> usize {
    match tokens[index] {
        TextToken::Array { end, .. } | TextToken::Object { end, .. } => end + 1,
        _ => index + 1,
    }
}

/// The fields in `start..end`, in save order.
fn token_fields<'t>(tokens: &'t [TextToken<'t>], start: usize, end: usize) -> Entries<'t> {
    let mut found = Vec::new();
    let mut index = start;
    while index < end {
        let Some(key) = tokens[index].as_scalar() else {
            break;
        };
        let value = index + 1;
        found.push((
            SaveEncoding.decode(key.as_bytes()),
            Node::Token(tokens, value),
        ));
        index = match tokens[value] {
            TextToken::Header(_) => after(tokens, value + 1),
            _ => after(tokens, value),
        };
    }
    found
}

/// Sort fields by key and group the values of repeated keys.
fn group(mut found: Entries<'_>) -> Entries<'_> {
    // Stable, so the values of a repeated key stay in save order.
    found.sort_by(|a, b| a.0.cmp(&b.0));

    let mut entries: Entries = Vec::with_capacity(found.len());
    for (key, value) in found {
        match entries.last_mut() {
            Some((last, node)) if *last == key => match node {
                Node::Repeated(values) => values.push(value),
                _ => *node = Node::Repeated(vec![node.clone(), value]),
            },
            _ => entries.push((key, value)),
        }
    }
    entries
}

fn text_node(field: Field<'_>) -> (Cow<'_, str>, Node<'_>) {
    (SaveEncoding.decode(field.key), Node::Text(field))
}

/// The sorted entries of plain text, with repeated keys grouped, or `None` if the
/// text needs the full parser.
fn text_fields(text: &[u8]) -> Option<Entries<'_>> {
    let (found, rest) = scan::fields(text);
    rest.is_empty()
        .then(|| group(found.into_iter().map(text_node).collect()))
}

/// Parse a field with unusual syntax like the full parser does.
fn parse_field(field: &Field) -> Result<Value, jomini::Error> {
    let parsed = parse_document(field.text)?;
    Ok(parsed.into_values().next().unwrap_or_default())
}

fn owned_entries<'t>(map: Map<String, Value>) -> Entries<'t> {
    map.into_iter()
        .map(|(key, value)| (Cow::Owned(key), Node::Owned(Rc::new(value))))
        .collect()
}

/// Whether the full parser accepts a field.
fn is_valid(field: &Field) -> bool {
    field.plain
        || TextTape::from_slice(field.text)
            .is_ok_and(|tape| is_plain(tape.tokens()) || parse_tape(&tape).is_ok())
}

/// Whether the full parser accepts a section. Parses only its unusual entries if it can,
/// because a section can be most of a save.
fn is_valid_section(section: &Field) -> bool {
    if section.plain {
        return true;
    }
    match section.inside().map(scan::fields) {
        Some((entries, [])) => entries.iter().all(is_valid),
        _ => is_valid(section),
    }
}

impl<'t> Node<'t> {
    /// The entries of this value sorted by key, or `None` if it is not a block.
    pub fn entries(&self) -> Option<Entries<'t>> {
        match self {
            Node::Text(field) => {
                let inside = field.inside()?;
                if inside.trim_ascii().is_empty() {
                    return None;
                }
                match text_fields(inside) {
                    // If the inside of a plain value is not fields it is a list.
                    None if !field.plain => match parse_field(field).ok()? {
                        Value::Object(map) => Some(owned_entries(map)),
                        _ => None,
                    },
                    entries => entries,
                }
            }
            Node::Token(tokens, index) => match tokens[*index] {
                TextToken::Object { end, .. } => Some(group(token_fields(tokens, index + 1, end))),
                TextToken::Header(_) => Node::Token(tokens, index + 1).entries(),
                _ => None,
            },
            Node::Repeated(_) => None,
            Node::Owned(value) => value.as_object().cloned().map(owned_entries),
            Node::Parsed(value) => value.as_object().map(|map| {
                map.iter()
                    .map(|(key, value)| (Cow::Borrowed(key.as_str()), Node::Parsed(value)))
                    .collect()
            }),
        }
    }

    /// Copy this value into a JSON tree.
    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).expect("save values are always valid JSON")
    }
}

fn serialize_entries<S: Serializer>(entries: &Entries, serializer: S) -> Result<S::Ok, S::Error> {
    let mut map = serializer.serialize_map(Some(entries.len()))?;
    for (key, value) in entries {
        map.serialize_entry(key, value)?;
    }
    map.end()
}

impl Serialize for Node<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Node::Parsed(value) => value.serialize(serializer),
            Node::Owned(value) => value.serialize(serializer),
            Node::Text(field) => {
                let value = &field.text[field.value..];
                if !value.starts_with(b"{") {
                    let text = value
                        .strip_prefix(b"\"")
                        .and_then(|quoted| quoted.strip_suffix(b"\""))
                        .unwrap_or(value);
                    return serializer.serialize_str(&SaveEncoding.decode(text));
                }
                if field.plain {
                    return Node::Token(&scan::value_tokens(field), 0).serialize(serializer);
                }
                // Only the unusual entries of a block need the full parser.
                if let Some(entries) = field.inside().and_then(text_fields) {
                    return serialize_entries(&entries, serializer);
                }
                let tape = TextTape::from_slice(field.text).map_err(S::Error::custom)?;
                if !is_plain(tape.tokens()) {
                    let value = parse_field(field).map_err(S::Error::custom)?;
                    return value.serialize(serializer);
                }
                // The key is the first token.
                Node::Token(tape.tokens(), 1).serialize(serializer)
            }
            Node::Repeated(values) => values.serialize(serializer),
            Node::Token(tokens, index) => match &tokens[*index] {
                TextToken::Object { end, .. } => {
                    serialize_entries(&group(token_fields(tokens, index + 1, *end)), serializer)
                }
                TextToken::Array { end, .. } => {
                    let mut list = serializer.serialize_seq(None)?;
                    let mut item = index + 1;
                    while item < *end {
                        list.serialize_element(&Node::Token(tokens, item))?;
                        item = after(tokens, item);
                    }
                    list.end()
                }
                TextToken::Header(_) => Node::Token(tokens, index + 1).serialize(serializer),
                token => {
                    let text = token.as_scalar().map(|text| text.as_bytes());
                    serializer.serialize_str(&SaveEncoding.decode(text.unwrap_or_default()))
                }
            },
        }
    }
}

/// The text of a save file entry, checked and ready to be read as a [`Document`].
pub struct Loaded<'t> {
    /// The sections that are parsed on demand.
    sections: Vec<Field<'t>>,
    /// Tokens of the text after them, or of the whole text if there are none.
    tape: TextTape<'t>,
    /// The whole document, only when its tape cannot be read directly.
    parsed: Option<HashMap<String, Value>>,
}

impl<'t> Loaded<'t> {
    pub fn new(text: &'t [u8]) -> Result<Self, jomini::Error> {
        let (sections, rest) = scan::fields(text);
        if sections.iter().all(is_valid_section) {
            match TextTape::from_slice(rest) {
                Ok(tape) if is_plain(tape.tokens()) => {
                    return Ok(Self {
                        sections,
                        tape,
                        parsed: None,
                    })
                }
                _ => {}
            }
        }
        Self::whole(text)
    }

    /// Parse the whole text now.
    pub fn whole(text: &'t [u8]) -> Result<Self, jomini::Error> {
        let tape = TextTape::from_slice(text)?;
        let parsed = if is_plain(tape.tokens()) {
            None
        } else {
            Some(parse_tape(&tape)?)
        };
        Ok(Self {
            sections: Vec::new(),
            tape,
            parsed,
        })
    }

    pub fn document(&'t self) -> Document<'t> {
        if let Some(parsed) = &self.parsed {
            return Document::from_parsed(parsed);
        }
        let tokens = self.tape.tokens();
        let mut found: Entries = self.sections.iter().copied().map(text_node).collect();
        found.extend(token_fields(tokens, 0, tokens.len()));
        Document::new(group(found))
    }

    /// Whether every section is parsed on demand.
    #[cfg(test)]
    pub fn is_on_demand(&self) -> bool {
        self.tape.tokens().is_empty()
    }
}

/// The top-level sections of a save file entry.
pub struct Document<'t> {
    sections: HashMap<Cow<'t, str>, Node<'t>>,
    /// Entries of the sections that were asked for, so lookups read a section once.
    entries: RefCell<HashMap<String, Rc<Entries<'t>>>>,
}

impl<'t> Document<'t> {
    /// Read sections from a document that was parsed in full.
    pub fn from_parsed(parsed: &'t HashMap<String, Value>) -> Self {
        Self::new(
            parsed
                .iter()
                .map(|(key, value)| (Cow::Borrowed(key.as_str()), Node::Parsed(value))),
        )
    }

    fn new(sections: impl IntoIterator<Item = (Cow<'t, str>, Node<'t>)>) -> Self {
        Self {
            sections: sections.into_iter().collect(),
            entries: RefCell::default(),
        }
    }

    pub fn get(&self, section: &str) -> Option<&Node<'t>> {
        self.sections.get(section)
    }

    pub fn sections(&self) -> impl Iterator<Item = (&str, &Node<'t>)> {
        self.sections.iter().map(|(key, node)| (key.as_ref(), node))
    }

    /// The entries of a section sorted by key; empty if it is missing or not a block.
    pub fn section_entries(&self, section: &str) -> Rc<Entries<'t>> {
        if let Some(entries) = self.entries.borrow().get(section) {
            return Rc::clone(entries);
        }
        let entries = Rc::new(
            self.get(section)
                .and_then(Node::entries)
                .unwrap_or_default(),
        );
        self.entries
            .borrow_mut()
            .insert(section.to_owned(), Rc::clone(&entries));
        entries
    }
}

/// Find a key in entries sorted by key.
pub fn find<'e, 't>(entries: &'e [(Cow<'t, str>, Node<'t>)], key: &str) -> Option<&'e Node<'t>> {
    entries
        .binary_search_by(|(candidate, _)| candidate.as_ref().cmp(key))
        .ok()
        .map(|index| &entries[index].1)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Every value read from the tape matches the full parse, byte for byte.
    fn assert_matches_full_parse(data: &[u8]) {
        let loaded = Loaded::whole(data).unwrap();
        assert!(loaded.parsed.is_none());
        let document = loaded.document();
        let parsed = parse_document(data).unwrap();
        assert_eq!(document.sections().count(), parsed.len());
        for (section, node) in document.sections() {
            let expected = &parsed[section];
            assert_eq!(
                serde_json::to_string(node).unwrap(),
                serde_json::to_string(expected).unwrap()
            );
            assert_eq!(&node.to_value(), expected);
            let entries = document.section_entries(section);
            let expected_entries = expected.as_object().cloned().unwrap_or_default();
            assert_eq!(entries.len(), expected_entries.len());
            for ((key, entry), (expected_key, expected_entry)) in
                entries.iter().zip(&expected_entries)
            {
                assert_eq!(key, expected_key);
                assert_eq!(&entry.to_value(), expected_entry);
                assert!(find(&entries, key).is_some());
            }
        }
    }

    #[test]
    fn values_match_the_full_parse() {
        assert_matches_full_parse(
            br#"
version="Pegasus v4.4.6"
player={ { name="p" country=0 } }
country={
    10={ name="Ten" ethos={ ethic="a" ethic="b" } }
    2={ list={ 1 2 3 } blocks={ { id=1 } { id=2 } } empty={} }
    2=none
    0={ p={ 1 } p={ 2 } p=none date="2200.01.01" on=yes "quoted key"="say \"hi\" " }
}
flag=1 flag=2 flag={ a=1 }
"#,
        );
    }

    #[test]
    fn headers_match_the_full_parse() {
        assert_matches_full_parse(
            b"a={ color=rgb { 100 200 50 } other=hsv { h=1 } after=1 } b=rgb { 1 2 } c={ rgb { 1 } }",
        );
    }

    #[test]
    fn text_encodings_match_the_full_parse() {
        assert_matches_full_parse(b"a={ city=\"M\xfcnchen\" b\xe9=\"\x80\" c=\"\x15Btext\x15!\" }");
        assert_matches_full_parse("a={ name=\"Fédération 星海共同体\" }".as_bytes());
        assert_matches_full_parse(b"");
    }

    fn read(data: &[u8]) -> Value {
        let loaded = Loaded::new(data).unwrap();
        let document = loaded.document();
        document
            .sections()
            .map(|(key, node)| (key.to_owned(), node.to_value()))
            .collect::<Map<_, _>>()
            .into()
    }

    #[test]
    fn empty_blocks_keep_their_place_in_a_list() {
        for (data, expected) in [
            (
                &b"a={ { } { } { b=1 } { } }"[..],
                json!([[], [], {"b": "1"}, []]),
            ),
            (b"a={ {} {} }", json!([[], []])),
            (b"a={ {} 1 \"x y\" }", json!([[], "1", "x y"])),
            (b"a={ { {} } { {} 2 } }", json!([[[]], [[], "2"]])),
            (
                b"a={ b={ {} { c={ {} 1 } } } }",
                json!({"b": [[], {"c": [[], "1"]}]}),
            ),
            (b"a={ p={} p={ {} 1 } }", json!({"p": [[], [[], "1"]]})),
            (b"a={ }", json!([])),
            // An empty block before the first key belongs to no list.
            (b"a={ {} b=1 }", json!({"b": "1"})),
        ] {
            let text = String::from_utf8_lossy(data);
            assert_eq!(read(data)["a"], expected, "{text}");
        }
    }

    #[test]
    fn unusual_syntax_does_not_change_the_lists_beside_it() {
        assert_eq!(
            read(b"a={ 1={ flags={ =5 } list={ {} { b=1 } } } 2={ list={ {} 1 } } }")["a"],
            json!({
                "1": {"flags": ["=", "5"], "list": [[], {"b": "1"}]},
                "2": {"list": [[], "1"]},
            })
        );
    }

    #[test]
    fn documents_with_unusual_syntax_are_not_plain() {
        for data in [
            &b"a={ 1 2 b=3 }"[..],
            b"a={ b=1 2 3 }",
            b"a={ b>1 }",
            b"a={ b!=1 }",
            b"a={ [[skill] b=1 ] }",
        ] {
            let tape = TextTape::from_slice(data).unwrap();
            assert!(!is_plain(tape.tokens()), "{:?}", tape.tokens());
        }
    }
}
