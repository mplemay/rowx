// Finds the relations whose columns a SQL text renames by position, as in `FROM t AS a(x, y)`.
//
// The plan prints such a column under its new name, so a catalog lookup by that name may describe another column.
// This is a lexical over-approximation: any name that is followed by an alias and `(` counts, whatever it names.
// A text that cannot be read this way renames anything.

use std::collections::HashSet;

// PostgreSQL truncates a longer identifier to this many bytes
const NAME_BYTES: usize = 63;

// the reserved and type-or-function keywords, none of which can be an alias without quotes; a word missing here
// only makes the answer more cautious
const NOT_ALIASES: [&str; 41] = [
    "as",
    "and",
    "case",
    "collate",
    "cross",
    "else",
    "end",
    "except",
    "fetch",
    "for",
    "from",
    "full",
    "group",
    "having",
    "ilike",
    "in",
    "inner",
    "intersect",
    "is",
    "join",
    "left",
    "like",
    "limit",
    "natural",
    "not",
    "offset",
    "on",
    "or",
    "order",
    "outer",
    "returning",
    "right",
    "select",
    "similar",
    "tablesample",
    "then",
    "union",
    "using",
    "when",
    "where",
    "window",
];

#[derive(Debug, Clone, PartialEq, Eq)]
enum Token {
    Word(String),
    Quoted(String),
    Symbol(u8),
}

impl Token {
    fn name(&self) -> Option<&str> {
        match self {
            Self::Word(name) | Self::Quoted(name) => Some(name),
            Self::Symbol(_) => None,
        }
    }

    fn is_word(&self, word: &str) -> bool {
        matches!(self, Self::Word(name) if name == word)
    }
}

fn truncated(mut name: String) -> String {
    let mut end = name.len().min(NAME_BYTES);
    while !name.is_char_boundary(end) {
        end -= 1;
    }
    name.truncate(end);
    name
}

// the index after the quote that closes the run opened at `start`
fn after_quoted(bytes: &[u8], start: usize, backslashes: bool) -> Option<usize> {
    let quote = *bytes.get(start)?;
    let mut index = start + 1;
    while let Some(&byte) = bytes.get(index) {
        if backslashes && byte == b'\\' {
            index += 1;
        } else if byte == quote {
            if bytes.get(index + 1) != Some(&quote) {
                return Some(index + 1);
            }
            index += 1;
        }
        index += 1;
    }
    None
}

// block comments nest
fn after_comment(bytes: &[u8], start: usize) -> Option<usize> {
    let mut depth = 0usize;
    let mut index = start;
    while index < bytes.len() {
        match bytes.get(index..index + 2) {
            Some(b"/*") => {
                depth += 1;
                index += 2;
            }
            Some(b"*/") => {
                depth -= 1;
                index += 2;
                if depth == 0 {
                    return Some(index);
                }
            }
            _ => index += 1,
        }
    }
    None
}

// the index after a `$tag$ ... $tag$` string; `start + 1` for a `$` that opens none, as in `$1`
fn after_dollar(text: &str, start: usize) -> Option<usize> {
    let rest = text.get(start + 1..)?;
    let tag = rest
        .find(|c: char| !(c.is_alphanumeric() || c == '_'))
        .unwrap_or(rest.len());
    if rest.as_bytes().get(tag) != Some(&b'$') || rest.starts_with(|c: char| c.is_ascii_digit()) {
        return Some(start + 1);
    }
    let quote = text.get(start..start + tag + 2)?;
    let body = start + quote.len();
    Some(body + text.get(body..)?.find(quote)? + quote.len())
}

const fn starts_word(byte: u8) -> bool {
    byte.is_ascii_alphabetic() || byte == b'_' || !byte.is_ascii()
}

const fn continues_word(byte: u8) -> bool {
    starts_word(byte) || byte.is_ascii_digit() || byte == b'$'
}

// `None` when the text cannot be read: an unterminated run, or a `U&"..."` identifier, whose name is encoded
fn tokens(text: &str) -> Option<Vec<Token>> {
    let bytes = text.as_bytes();
    let mut found = Vec::new();
    let mut index = 0;
    while let Some(&byte) = bytes.get(index) {
        let next = bytes.get(index + 1).copied();
        match byte {
            b'-' if next == Some(b'-') => {
                index += bytes
                    .get(index..)?
                    .iter()
                    .position(|b| matches!(b, b'\n' | b'\r'))
                    .unwrap_or(bytes.len() - index);
            }
            b'/' if next == Some(b'*') => index = after_comment(bytes, index)?,
            b'\'' => {
                index = after_quoted(bytes, index, false)?;
                found.push(Token::Symbol(b'\''));
            }
            b'"' => {
                let end = after_quoted(bytes, index, false)?;
                let name = text.get(index + 1..end - 1)?.replace("\"\"", "\"");
                found.push(Token::Quoted(truncated(name)));
                index = end;
            }
            b'$' => index = after_dollar(text, index)?,
            b'e' | b'E' if next == Some(b'\'') => {
                index = after_quoted(bytes, index + 1, true)?;
                found.push(Token::Symbol(b'\''));
            }
            b'u' | b'U' if bytes.get(index + 1..index + 3) == Some(b"&\"") => return None,
            _ if starts_word(byte) => {
                let length = bytes
                    .get(index..)?
                    .iter()
                    .take_while(|b| continues_word(**b))
                    .count();
                let word = text.get(index..index + length)?.to_ascii_lowercase();
                found.push(Token::Word(truncated(word)));
                index += length;
            }
            _ => {
                if !byte.is_ascii_whitespace() {
                    found.push(Token::Symbol(byte));
                }
                index += 1;
            }
        }
    }
    Some(found)
}

fn is_alias(token: &Token) -> bool {
    match token {
        Token::Word(word) => !NOT_ALIASES.contains(&word.as_str()),
        Token::Quoted(_) => true,
        Token::Symbol(_) => false,
    }
}

// whether an alias and a column list follow, after the `*` or `)` that may close `t *` and `ONLY (t)`
fn has_column_list(rest: &[Token]) -> bool {
    let mut rest = rest;
    while let [Token::Symbol(b'*' | b')'), tail @ ..] = rest {
        rest = tail;
    }
    match rest {
        [first, alias, Token::Symbol(b'('), ..] if first.is_word("as") => is_alias(alias),
        [alias, Token::Symbol(b'('), ..] => is_alias(alias),
        _ => false,
    }
}

// `INSERT INTO t AS a (x)` lists the columns to insert and renames nothing
fn is_insert_target(before: &[Token]) -> bool {
    let before = match before {
        [head @ .., _, Token::Symbol(b'.')] => head,
        _ => before,
    };
    before.last().is_some_and(|token| token.is_word("into"))
}

/// The names, without their schema, that `text` gives a column alias list. `None` when the text cannot be read.
#[must_use]
pub fn renamed_relations(text: &str) -> Option<HashSet<String>> {
    let tokens = tokens(text)?;
    Some(
        tokens
            .iter()
            .enumerate()
            .filter_map(|(at, token)| {
                let name = token.name()?;
                let renamed =
                    has_column_list(tokens.get(at + 1..)?) && !is_insert_target(tokens.get(..at)?);
                renamed.then(|| name.to_owned())
            })
            .collect(),
    )
}

#[cfg(test)]
mod tests {
    use super::renamed_relations;

    fn renames(text: &str) -> bool {
        renamed_relations(text).is_none_or(|names| names.contains("t"))
    }

    #[test]
    fn a_column_alias_list_is_found_in_every_spelling() {
        for text in [
            "SELECT id FROM t a(id, n)",
            "SELECT id FROM t AS a (id, n)",
            "SELECT id FROM T a(id)",
            "SELECT id FROM \"t\" \"a\"(id)",
            "SELECT id FROM public.t a(id)",
            "SELECT id FROM \"public\".\"t\" a(id)",
            "SELECT id FROM ONLY t a(id)",
            "SELECT id FROM ONLY (t) a(id)",
            "SELECT id FROM t * a(id)",
            "SELECT id FROM t values(id)",
            "SELECT id FROM t/* a /* nested */ comment */a--x\n(id)",
            "SELECT id FROM x JOIN t AS a(id) ON true",
            "SELECT id FROM x, t a(id)",
            "WITH c AS (SELECT id FROM t a(id)) SELECT id FROM c",
            "SELECT 'it''s', E'\\'', $q$ ' $q$, $1 FROM t a(id)",
            "SELECT id FROM U&\"\\0074\" a(id)",
            "SELECT 'unterminated",
        ] {
            assert!(renames(text), "{text}");
        }
    }

    #[test]
    fn other_uses_of_a_name_rename_nothing() {
        for text in [
            "SELECT id FROM t",
            "SELECT id FROM t a WHERE (a.id > 0)",
            "SELECT id FROM t WHERE (id > 0)",
            "SELECT id FROM x JOIN t ON (x.id = t.id)",
            "SELECT id FROM t UNION (SELECT 1)",
            "SELECT count(*) FROM t GROUP BY (id)",
            "INSERT INTO t (id) VALUES (1)",
            "INSERT INTO t AS a (id) VALUES (1)",
            "INSERT INTO public.t AS a (id) VALUES (1)",
            "WITH t AS (SELECT 1) SELECT * FROM t",
            "SELECT 't a(id)' -- t a(id)\n /* t a(id) */ FROM x",
            "SELECT $q$ t a(id) $q$ FROM x",
            "SELECT id FROM x a(id)",
        ] {
            assert!(!renames(text), "{text}");
        }
    }

    #[test]
    fn a_long_name_is_truncated_as_the_server_does() {
        let long = "r".repeat(70);
        let names = renamed_relations(&format!("SELECT 1 FROM {long} a(x)"));
        assert!(names.is_some_and(|names| names.contains(&"r".repeat(63))));
    }
}
