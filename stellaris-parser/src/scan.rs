//! Find the fields of a save without tokenizing their values.
//!
//! The scanner reads the whole text but accepts only the plain syntax that the game
//! writes: `key=value` fields, lists and blocks, with every quote and brace closed.
//! For that syntax each field can be parsed alone with the same result as in a parse
//! of the whole text. Anything else (operators, comments, headers, lists that turn
//! into blocks, damaged text) is refused, not interpreted, so that the full parser
//! decides what it means or which error it is.

/// A `key=value` field.
#[derive(Clone, Copy)]
pub struct Field<'t> {
    /// The key without its quotes.
    pub key: &'t [u8],
    /// The whole field, from its key to the end of its value.
    pub text: &'t [u8],
    /// Where the value starts in `text`.
    pub value: usize,
}

/// The fields of a document or of the inside of a block, in save order, or `None` if
/// any of the text is not plain syntax.
pub fn fields(text: &[u8]) -> Option<Vec<Field<'_>>> {
    let mut scanner = Scanner { text, position: 0 };
    let mut found = Vec::new();
    loop {
        scanner.space();
        let start = scanner.position;
        if start == text.len() {
            return Some(found);
        }
        let key = scanner.scalar()?;
        scanner.equals()?;
        let value = scanner.position - start;
        if scanner.take(b'{') {
            scanner.block()?;
        } else {
            scanner.scalar()?;
        }
        found.push(Field {
            key,
            text: &text[start..scanner.position],
            value,
        });
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Byte {
    Space,
    /// Ends unquoted text.
    Delimiter,
    /// Part of unquoted text.
    Text,
    /// Means something else to the parser, or is not expected in a save.
    Refused,
}

const BYTES: [Byte; 256] = {
    let mut bytes = [Byte::Text; 256];
    let mut control = 0;
    while control < 0x20 {
        bytes[control] = Byte::Refused;
        control += 1;
    }
    let refused = b"\x7f!\"#;<>?@[\\]";
    let mut index = 0;
    while index < refused.len() {
        bytes[refused[index] as usize] = Byte::Refused;
        index += 1;
    }
    bytes[b' ' as usize] = Byte::Space;
    bytes[b'\t' as usize] = Byte::Space;
    bytes[b'\r' as usize] = Byte::Space;
    bytes[b'\n' as usize] = Byte::Space;
    bytes[b'=' as usize] = Byte::Delimiter;
    bytes[b'{' as usize] = Byte::Delimiter;
    bytes[b'}' as usize] = Byte::Delimiter;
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

    /// Read quoted or unquoted text and return it without quotes.
    fn scalar(&mut self) -> Option<&'t [u8]> {
        let mut start = self.position;
        if self.take(b'"') {
            start += 1;
            loop {
                match self.peek()? {
                    b'"' => break,
                    b'\\' => self.position += 2,
                    _ => self.position += 1,
                }
            }
            self.position += 1;
            return Some(&self.text[start..self.position - 1]);
        }
        if self.peek() == Some(BYTE_ORDER_MARK) {
            return None;
        }
        while let Some(byte) = self.peek() {
            match BYTES[usize::from(byte)] {
                Byte::Text => self.position += 1,
                Byte::Space | Byte::Delimiter => break,
                Byte::Refused => return None,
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

    /// Read the rest of a block or list after its `{`.
    fn block(&mut self) -> Option<()> {
        let mut outer = Vec::new();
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
}
