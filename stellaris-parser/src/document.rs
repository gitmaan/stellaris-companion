//! Read a save without copying it.
//!
//! A session asks for a fraction of a save, while a JSON tree or even the parser's
//! tape of the whole save takes several times the memory of its text. A [`Document`]
//! finds where each section is and parses a value only when a request needs it. A
//! save with unusual syntax is parsed as a whole instead, and read from its tape.
//! Both give the same result as [`crate::grouped::parse_document`]: repeated keys
//! become a list in save order and keys are sorted.

use std::borrow::Cow;
use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;

use jomini::{Encoding, TextTape, TextToken};
use serde::ser::{Error, Serialize, SerializeMap, SerializeSeq, Serializer};
use serde_json::Value;

use crate::grouped::SaveEncoding;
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
    /// The fields of a repeated key, in save order.
    RepeatedText(Vec<Field<'t>>),
    /// The value that starts at this index of a plain tape.
    Token(&'t [TextToken<'t>], usize),
    /// The values of a repeated key, in save order.
    Repeated(&'t [TextToken<'t>], Vec<usize>),
    /// A value of a document that was parsed in full.
    Parsed(&'t Value),
}

/// The index after the list or block that opens at `index`, or after a scalar.
fn after(tokens: &[TextToken], index: usize) -> usize {
    match tokens[index] {
        TextToken::Array { end, .. } | TextToken::Object { end, .. } => end + 1,
        _ => index + 1,
    }
}

/// The sorted entries of the fields in `start..end`, with repeated keys grouped.
fn fields<'t>(tokens: &'t [TextToken<'t>], start: usize, end: usize) -> Entries<'t> {
    let mut found: Vec<(Cow<'t, str>, usize)> = Vec::new();
    let mut index = start;
    while index < end {
        let Some(key) = tokens[index].as_scalar() else {
            break;
        };
        let value = index + 1;
        found.push((SaveEncoding.decode(key.as_bytes()), value));
        index = match tokens[value] {
            TextToken::Header(_) => after(tokens, value + 1),
            _ => after(tokens, value),
        };
    }
    // Stable, so the values of a repeated key stay in save order.
    found.sort_by(|a, b| a.0.cmp(&b.0));

    let mut entries: Entries<'t> = Vec::with_capacity(found.len());
    for (key, value) in found {
        match entries.last_mut() {
            Some((last, node)) if *last == key => match node {
                Node::Repeated(_, values) => values.push(value),
                Node::Token(_, first) => *node = Node::Repeated(tokens, vec![*first, value]),
                _ => unreachable!("tape fields stay on the tape"),
            },
            _ => entries.push((key, Node::Token(tokens, value))),
        }
    }
    entries
}

/// The sorted entries of plain text, with repeated keys grouped, or `None` if the
/// text needs the full parser.
fn text_fields(text: &[u8]) -> Option<Entries<'_>> {
    let mut found: Vec<(Cow<str>, Field)> = scan::fields(text)?
        .into_iter()
        .map(|field| (SaveEncoding.decode(field.key), field))
        .collect();
    // Stable, so the values of a repeated key stay in save order.
    found.sort_by(|a, b| a.0.cmp(&b.0));

    let mut entries: Entries = Vec::with_capacity(found.len());
    for (key, field) in found {
        match entries.last_mut() {
            Some((last, node)) if *last == key => match node {
                Node::RepeatedText(fields) => fields.push(field),
                Node::Text(first) => *node = Node::RepeatedText(vec![*first, field]),
                _ => unreachable!("text fields stay text"),
            },
            _ => entries.push((key, Node::Text(field))),
        }
    }
    Some(entries)
}

impl<'t> Node<'t> {
    /// The entries of this value sorted by key, or `None` if it is not a block.
    pub fn entries(&self) -> Option<Entries<'t>> {
        match self {
            // The scan accepted this value, so if its inside is not fields it is a list.
            Node::Text(Field { text, value, .. }) => text[*value..]
                .strip_prefix(b"{")
                .and_then(|inside| inside.strip_suffix(b"}"))
                .filter(|inside| !inside.trim_ascii().is_empty())
                .and_then(text_fields),
            Node::RepeatedText(_) => None,
            Node::Token(tokens, index) => match tokens[*index] {
                TextToken::Object { end, .. } => Some(fields(tokens, index + 1, end)),
                TextToken::Header(_) => Node::Token(tokens, index + 1).entries(),
                _ => None,
            },
            Node::Repeated(..) => None,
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

impl Serialize for Node<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Node::Parsed(value) => value.serialize(serializer),
            Node::Text(field) => {
                let value = &field.text[field.value..];
                if !value.starts_with(b"{") {
                    let text = value
                        .strip_prefix(b"\"")
                        .and_then(|quoted| quoted.strip_suffix(b"\""))
                        .unwrap_or(value);
                    return serializer.serialize_str(&SaveEncoding.decode(text));
                }
                let tape = TextTape::from_slice(field.text).map_err(S::Error::custom)?;
                // The key is the first token.
                Node::Token(tape.tokens(), 1).serialize(serializer)
            }
            Node::RepeatedText(fields) => {
                let mut list = serializer.serialize_seq(Some(fields.len()))?;
                for field in fields {
                    list.serialize_element(&Node::Text(*field))?;
                }
                list.end()
            }
            Node::Repeated(tokens, values) => {
                let mut list = serializer.serialize_seq(Some(values.len()))?;
                for value in values {
                    list.serialize_element(&Node::Token(tokens, *value))?;
                }
                list.end()
            }
            Node::Token(tokens, index) => match &tokens[*index] {
                TextToken::Object { end, .. } => {
                    let entries = fields(tokens, index + 1, *end);
                    let mut map = serializer.serialize_map(Some(entries.len()))?;
                    for (key, value) in &entries {
                        map.serialize_entry(key, value)?;
                    }
                    map.end()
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

/// The top-level sections of a save file entry.
pub struct Document<'t> {
    sections: HashMap<Cow<'t, str>, Node<'t>>,
    /// Entries of the sections that were asked for, so lookups read a section once.
    entries: RefCell<HashMap<String, Rc<Entries<'t>>>>,
}

impl<'t> Document<'t> {
    /// Find the sections of a save without parsing them, or `None` if the save has to
    /// be parsed as a whole because its syntax is not plain.
    pub fn from_text(text: &'t [u8]) -> Option<Self> {
        text_fields(text).map(Self::new)
    }

    /// Read sections straight from a tape that `is_plain`.
    pub fn from_tape(tokens: &'t [TextToken<'t>]) -> Self {
        Self::new(fields(tokens, 0, tokens.len()))
    }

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
    use crate::grouped::parse_document;
    use jomini::TextTape;

    /// Every value read from the tape matches the full parse, byte for byte.
    fn assert_matches_full_parse(data: &[u8]) {
        let tape = TextTape::from_slice(data).unwrap();
        assert!(is_plain(tape.tokens()));
        let document = Document::from_tape(tape.tokens());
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
