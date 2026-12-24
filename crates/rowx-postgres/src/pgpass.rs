//! libpq's password file: `host:port:database:user:password`, one entry a line. A `*` field matches
//! anything, a backslash escapes `:` and itself, `#` starts a comment line and the first match wins.

use std::fs::File;
use std::io::{ErrorKind, Read};
use std::path::{Path, PathBuf};

use crate::error::Error;

/// What reading the password file gave.
#[derive(Debug, PartialEq, Eq)]
pub enum PassFile {
    /// There is no such file, which is not worth a word.
    Missing,
    /// The file exists and was not used; the reason names no path and no content.
    Ignored(&'static str),
    Contents(Contents),
}

/// The bytes of a password file, which a Debug print never shows.
#[derive(PartialEq, Eq)]
pub struct Contents(pub Vec<u8>);

impl std::fmt::Debug for Contents {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "<{} bytes redacted>", self.0.len())
    }
}

const UNREADABLE: &str = "the PostgreSQL password file was ignored: it could not be read";

/// `$HOME/.pgpass`, or `%APPDATA%\postgresql\pgpass.conf` on Windows.
///
/// # Errors
/// What `env` gives for a variable it cannot read.
pub fn default_path(
    env: &dyn Fn(&str) -> Result<Option<String>, Error>,
) -> Result<Option<PathBuf>, Error> {
    let (variable, file) = if cfg!(windows) {
        ("APPDATA", "postgresql/pgpass.conf")
    } else {
        ("HOME", ".pgpass")
    };
    let base = env(variable)?.filter(|v| !v.is_empty());
    Ok(base.map(|dir| PathBuf::from(dir).join(file)))
}

/// Reads the file, under libpq's rules: a regular file, and on Unix one that only its owner can use.
#[must_use]
pub fn read(path: &Path) -> PassFile {
    let failed = |kind: ErrorKind| match kind {
        ErrorKind::NotFound => PassFile::Missing,
        _ => PassFile::Ignored(UNREADABLE),
    };
    // checked before the open, which would block on a FIFO
    match std::fs::metadata(path) {
        Ok(metadata) if !metadata.is_file() => {
            return PassFile::Ignored(
                "the PostgreSQL password file was ignored: it is not a regular file",
            );
        }
        Ok(_) => {}
        Err(e) => return failed(e.kind()),
    }
    let mut file = match File::open(path) {
        Ok(file) => file,
        Err(e) => return failed(e.kind()),
    };
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        match file.metadata() {
            Ok(metadata) if metadata.permissions().mode() & 0o077 != 0 => {
                return PassFile::Ignored(
                    "the PostgreSQL password file was ignored: it has group or world access; use mode 0600 or less",
                );
            }
            Ok(_) => {}
            Err(e) => return failed(e.kind()),
        }
    }
    let mut bytes = Vec::new();
    match file.read_to_end(&mut bytes) {
        Ok(_) => PassFile::Contents(Contents(bytes)),
        Err(e) => failed(e.kind()),
    }
}

/// The password of the first entry that matches. `hosts` are the names this one server goes by.
/// An entry with an empty password still ends the search, as in libpq.
#[must_use]
pub fn find(
    contents: &[u8],
    hosts: &[&str],
    port: &str,
    database: &str,
    user: &str,
) -> Option<Vec<u8>> {
    contents.split(|&b| b == b'\n').find_map(|line| {
        let mut line = line;
        while let Some(shorter) = line.strip_suffix(b"\r") {
            line = shorter;
        }
        if line.starts_with(b"#") {
            return None;
        }
        let rest = hosts.iter().find_map(|host| field(line, host.as_bytes()))?;
        let rest = field(rest, port.as_bytes())?;
        let rest = field(rest, database.as_bytes())?;
        let rest = field(rest, user.as_bytes())?;
        Some(unescape(rest))
    })
}

// what follows the next field of `line`, if that field is `*` or spells `token`
fn field<'a>(line: &'a [u8], token: &[u8]) -> Option<&'a [u8]> {
    if let Some(rest) = line.strip_prefix(b"*:") {
        return Some(rest);
    }
    let mut rest = line;
    let mut wanted = token;
    loop {
        let (escaped, byte, tail) = match rest {
            [b'\\', byte, tail @ ..] => (true, *byte, tail),
            [] | [b'\\'] => return None,
            [byte, tail @ ..] => (false, *byte, tail),
        };
        if byte == b':' && !escaped && wanted.is_empty() {
            return Some(tail);
        }
        let (first, remaining) = wanted.split_first()?;
        if byte != *first {
            return None;
        }
        rest = tail;
        wanted = remaining;
    }
}

// the password ends at the first unescaped colon
fn unescape(mut raw: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(raw.len());
    loop {
        match raw {
            [] | [b':', ..] => return out,
            [b'\\', byte, tail @ ..] | [byte, tail @ ..] => {
                out.push(*byte);
                raw = tail;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lookup(contents: &str, host: &str, port: &str, db: &str, user: &str) -> Option<String> {
        find(contents.as_bytes(), &[host], port, db, user)
            .map(|p| String::from_utf8_lossy(&p).into_owned())
    }

    fn any(contents: &str) -> Option<String> {
        lookup(contents, "h", "5432", "d", "u")
    }

    #[test]
    fn the_first_matching_line_wins() {
        let file = "other:5432:d:u:no\nh:5432:d:u:first\n*:*:*:*:second\n";
        assert_eq!(any(file).as_deref(), Some("first"));
        assert_eq!(lookup(file, "x", "1", "y", "z").as_deref(), Some("second"));
    }

    #[test]
    fn a_wildcard_is_a_whole_field_star() {
        assert_eq!(any("*:*:*:*:p").as_deref(), Some("p"));
        assert_eq!(any("h*:5432:d:u:p"), None);
        assert_eq!(any("\\*:5432:d:u:p"), None);
        assert_eq!(
            lookup("\\*:5432:d:u:p", "*", "5432", "d", "u").as_deref(),
            Some("p")
        );
    }

    #[test]
    fn backslashes_escape_colons_and_backslashes() {
        assert_eq!(
            lookup(
                "\\:\\:1:5432:a\\:b:c\\\\d:p\\:q\\\\r",
                "::1",
                "5432",
                "a:b",
                "c\\d"
            )
            .as_deref(),
            Some("p:q\\r")
        );
        // an unescaped colon ends the password, and a trailing backslash stands for itself
        assert_eq!(any("h:5432:d:u:pa:ss").as_deref(), Some("pa"));
        assert_eq!(any("h:5432:d:u:p\\").as_deref(), Some("p\\"));
    }

    #[test]
    fn comments_blank_and_short_lines_are_skipped() {
        let file = "#*:*:*:*:comment\n\nh:5432:d\n  # not a comment\nh:5432:d:u:p\r\n";
        assert_eq!(any(file).as_deref(), Some("p"));
        assert_eq!(any("h:5432:d:u"), None);
        assert_eq!(any("h:5432:d:u:").as_deref(), Some(""));
        assert_eq!(any("h:54320:d:u:p"), None);
        assert_eq!(any("h:543:d:u:p"), None);
    }

    #[test]
    fn any_of_the_host_names_matches_on_the_first_line_that_has_one() {
        let file = b"/tmp:5432:d:u:path\nlocalhost:5432:d:u:local";
        assert_eq!(
            find(file, &["localhost", "/tmp"], "5432", "d", "u"),
            Some(b"path".to_vec())
        );
    }

    #[test]
    fn the_default_path_comes_from_the_environment_only() -> Result<(), Error> {
        assert_eq!(default_path(&|_| Ok(None))?, None);
        assert_eq!(default_path(&|_| Ok(Some(String::new())))?, None);
        let path = default_path(&|name| Ok(Some(format!("/{name}"))))?;
        if cfg!(windows) {
            assert_eq!(
                path,
                Some(Path::new("/APPDATA").join("postgresql").join("pgpass.conf"))
            );
        } else {
            assert_eq!(path, Some(PathBuf::from("/HOME/.pgpass")));
        }
        Ok(())
    }

    #[test]
    fn contents_are_not_shown() {
        let shown = format!("{:?}", PassFile::Contents(Contents(b"zq9".to_vec())));
        assert!(!shown.contains("zq9") && !shown.contains("122"), "{shown}");
    }

    #[cfg(unix)]
    #[test]
    fn a_shared_file_and_a_directory_are_ignored() -> std::io::Result<()> {
        use std::os::unix::fs::PermissionsExt;

        let dir = std::env::temp_dir().join(format!("rowx-pgpass-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let path = dir.join("pgpass");
        std::fs::write(&path, "*:*:*:*:p\n")?;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o640))?;
        let shared = read(&path);
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
        let private = read(&path);
        let directory = read(&dir);
        let missing = read(&dir.join("none"));
        std::fs::remove_dir_all(&dir)?;
        assert!(matches!(shared, PassFile::Ignored(reason) if reason.contains("group or world")));
        assert!(matches!(private, PassFile::Contents(_)));
        assert!(matches!(directory, PassFile::Ignored(_)));
        assert_eq!(missing, PassFile::Missing);
        Ok(())
    }
}
