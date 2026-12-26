//! Find the fields of a save without tokenizing their values.
//!
//! The scanner reads the whole text but accepts only the plain syntax that the game
//! writes: `key=value` fields, lists and blocks, with every quote and brace closed.
//! For that syntax each field can be parsed alone with the same result as in a parse
//! of the whole text. Anything else inside a value (operators, comments, headers,
//! fields without a key, lists that turn into blocks) is not interpreted: the scanner
//! only finds where the value ends, and the full parser decides what it means or
//! which error it is. The scan stops where even that is uncertain.

use jomini::{Scalar, TextToken};

/// A `key=value` field.
#[derive(Clone, Copy)]
pub struct Field<'t> {
    /// The key without its quotes.
    pub key: &'t [u8],
    /// The whole field, from its key to the end of its value.
    pub text: &'t [u8],
    /// Where the value starts in `text`.
    pub value: usize,
    /// Whether the value is only plain syntax, so it cannot be an error.
    pub plain: bool,
}

impl<'t> Field<'t> {
    /// The text between the braces of the value, or `None` if it is a word.
    pub fn inside(&self) -> Option<&'t [u8]> {
        self.text[self.value..]
            .strip_prefix(b"{")?
            .strip_suffix(b"}")
    }
}

/// The fields of a document or of the inside of a block, in save order, and the text
/// where the scan stopped, empty if it read everything.
///
/// The rest starts at a field that was read, not after it, because the text that
/// follows a value can change its meaning (`a=rgb { 1 2 3 }`).
pub fn fields(text: &[u8]) -> (Vec<Field<'_>>, &[u8]) {
    let mut scanner = Scanner { text, position: 0 };
    let mut found = Vec::new();
    loop {
        scanner.space();
        if scanner.position == text.len() {
            return (found, &[]);
        }
        match scanner.field() {
            Some(field) => found.push(field),
            None => {
                let rest = found.pop().map_or(text, |last: Field| {
                    &text[last.text.as_ptr() as usize - text.as_ptr() as usize..]
                });
                return (found, rest);
            }
        }
    }
}

/// The tokens of the value of a plain field.
///
/// The parser's own tape skips empty blocks at the start of a list, so the values
/// after them would move to other positions: it reads `{ { } { a=1 } }` like
/// `{ { a=1 } }`. These tokens keep them.
pub fn value_tokens<'t>(field: &Field<'t>) -> Vec<TextToken<'t>> {
    debug_assert!(field.plain);
    let mut scanner = Scanner {
        text: field.text,
        position: field.value,
    };
    let mut tokens = Vec::new();
    let mut open = Vec::new();
    loop {
        scanner.space();
        if scanner.take(b'{') {
            open.push(tokens.len());
            tokens.push(TextToken::Array {
                end: 0,
                mixed: false,
            });
        } else if scanner.take(b'}') {
            let Some(start) = open.pop() else { break };
            let close = tokens.len();
            if let TextToken::Array { end, .. } | TextToken::Object { end, .. } = &mut tokens[start]
            {
                *end = close;
            }
            tokens.push(TextToken::End(start));
        } else if scanner.take(b'=') {
            // A first word with `=` after it is a key, so this is a block.
            if let Some(&start) = open.last().filter(|start| *start + 2 == tokens.len()) {
                tokens[start] = TextToken::Object {
                    end: 0,
                    mixed: false,
                };
            }
        } else {
            let quoted = scanner.peek() == Some(b'"');
            let Some(text) = scanner.scalar().map(Scalar::new) else {
                break;
            };
            tokens.push(if quoted {
                TextToken::Quoted(text)
            } else {
                TextToken::Unquoted(text)
            });
        }
    }
    tokens
}

#[derive(Clone, Copy, PartialEq)]
enum Byte {
    Space,
    /// Ends unquoted text.
    Delimiter,
    /// Part of unquoted text.
    Text,
    /// The parser's reading of unquoted text with this byte depends on what is around it.
    Uncertain,
}

const BYTES: [Byte; 256] = {
    let mut bytes = [Byte::Text; 256];
    bytes[b' ' as usize] = Byte::Space;
    bytes[b'\t' as usize] = Byte::Space;
    bytes[b'\r' as usize] = Byte::Space;
    bytes[b'\n' as usize] = Byte::Space;
    bytes[b'=' as usize] = Byte::Delimiter;
    bytes[b'{' as usize] = Byte::Delimiter;
    bytes[b'}' as usize] = Byte::Delimiter;
    bytes[b'<' as usize] = Byte::Delimiter;
    bytes[b'>' as usize] = Byte::Delimiter;
    bytes[b'#' as usize] = Byte::Delimiter;
    bytes[b'[' as usize] = Byte::Uncertain;
    bytes[b']' as usize] = Byte::Uncertain;
    bytes[b'!' as usize] = Byte::Uncertain;
    bytes[0x0b] = Byte::Uncertain;
    bytes[0x0c] = Byte::Uncertain;
    bytes
};

/// First byte of a UTF-8 byte order mark, which the parser drops at the start of a text.
const BYTE_ORDER_MARK: u8 = 0xef;

struct Scanner<'t> {
    text: &'t [u8],
    position: usize,
}

impl<'t> Scanner<'t> {
    fn peek(&self) -> Option<u8> {
        self.text.get(self.position).copied()
    }

    fn take(&mut self, byte: u8) -> bool {
        let found = self.peek() == Some(byte);
        self.position += usize::from(found);
        found
    }

    fn space(&mut self) {
        while self
            .peek()
            .is_some_and(|byte| BYTES[usize::from(byte)] == Byte::Space)
        {
            self.position += 1;
        }
    }

    /// Read `=` and the space around it.
    fn equals(&mut self) -> Option<()> {
        self.space();
        self.take(b'=').then(|| self.space())
    }

    /// Read a `key=value` field.
    fn field(&mut self) -> Option<Field<'t>> {
        let start = self.position;
        let key = self.scalar()?;
        self.equals()?;
        let value = self.position - start;
        let mut plain = true;
        if self.take(b'{') {
            let mut outer = Vec::new();
            if self.block(&mut outer).is_none() {
                self.skip_blocks(outer.len() + 1)?;
                plain = false;
            }
        } else {
            self.scalar()?;
        }
        Some(Field {
            key,
            text: &self.text[start..self.position],
            value,
            plain,
        })
    }

    /// Read quoted or unquoted text and return it without quotes. If there is none,
    /// the position does not change.
    fn scalar(&mut self) -> Option<&'t [u8]> {
        let start = self.position;
        if self.take(b'"') {
            loop {
                match self.peek() {
                    Some(b'"') => break,
                    Some(b'\\') => self.position += 2,
                    Some(_) => self.position += 1,
                    None => {
                        self.position = start;
                        return None;
                    }
                }
            }
            self.position += 1;
            return Some(&self.text[start + 1..self.position - 1]);
        }
        // A semicolon is space here, but part of the text later.
        if matches!(self.peek(), Some(b';' | BYTE_ORDER_MARK)) {
            return None;
        }
        while let Some(byte) = self.peek() {
            match BYTES[usize::from(byte)] {
                Byte::Text => self.position += 1,
                Byte::Space | Byte::Delimiter => break,
                Byte::Uncertain => {
                    self.position = start;
                    return None;
                }
            }
        }
        (self.position > start).then(|| &self.text[start..self.position])
    }

    /// Read the start of a block or list after its `{`: the first key and its `=`, or
    /// the first text of a list. Returns whether it is a block, so whether a value is next.
    fn open(&mut self) -> Option<bool> {
        self.space();
        if matches!(self.peek()?, b'{' | b'}') {
            return Some(false);
        }
        self.scalar()?;
        Some(self.equals().is_some())
    }

    /// Read the rest of a block or list after its `{`. If it is not plain, the position
    /// is where a word or symbol starts and `outer` has the blocks around that one.
    fn block(&mut self, outer: &mut Vec<bool>) -> Option<()> {
        let mut keyed = self.open()?;
        let mut value_next = keyed;
        loop {
            if !value_next {
                self.space();
                if self.take(b'}') {
                    match outer.pop() {
                        Some(parent) => keyed = parent,
                        None => return Some(()),
                    }
                    continue;
                }
                if keyed {
                    self.scalar()?;
                    self.equals()?;
                }
            }
            if self.take(b'{') {
                outer.push(keyed);
                keyed = self.open()?;
                value_next = keyed;
            } else {
                self.scalar()?;
                value_next = false;
            }
        }
    }

    /// Find the end of the `depth` blocks that are open. Whatever the words between
    /// quotes, comments and braces mean, the parser reads the same ones or fails.
    fn skip_blocks(&mut self, mut depth: usize) -> Option<()> {
        while depth > 0 {
            self.space();
            match self.peek()? {
                b'{' => depth += 1,
                b'}' => depth -= 1,
                b'=' | b'<' | b'>' | b';' => {}
                b'#' => {
                    while self.peek()? != b'\n' {
                        self.position += 1;
                    }
                }
                _ => {
                    self.scalar()?;
                    continue;
                }
            }
            self.position += 1;
        }
        Some(())
    }
}
