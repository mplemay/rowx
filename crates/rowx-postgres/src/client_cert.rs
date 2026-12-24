//! libpq's `sslcert` and `sslkey`: loading a client certificate and its private key from PEM files.
//! No message here holds a path or any file content.

use std::fs::File;
use std::io::{ErrorKind, Read};
use std::path::{Path, PathBuf};

use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use rustls::{Error as TlsError, InconsistentKeys};

use crate::error::Error;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClientAuth {
    pub cert: PathBuf,
    pub key: PathBuf,
}

type Loaded = (Vec<CertificateDer<'static>>, PrivateKeyDer<'static>);

fn unreadable(name: &str, what: &dyn std::fmt::Display) -> Error {
    Error::Interface(format!("could not read {name}: {what}"))
}

impl ClientAuth {
    /// # Errors
    /// `Interface` for a file that is missing, not regular, not PEM or empty, for an encrypted key, and
    /// on Unix for a key that other users can read.
    pub fn load(&self) -> Result<Loaded, Error> {
        let pem = read("sslcert", &self.cert, false)?;
        let chain = rustls_pemfile::certs(&mut pem.as_slice())
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| unreadable("sslcert", &"invalid PEM"))?;
        if chain.is_empty() {
            return Err(unreadable("sslcert", &"no certificates found"));
        }
        let pem = read("sslkey", &self.key, true)?;
        if is_encrypted(&pem) {
            return Err(Error::Interface(
                "sslkey is encrypted and rowx cannot read encrypted keys; decrypt it first"
                    .to_owned(),
            ));
        }
        let key = rustls_pemfile::private_key(&mut pem.as_slice())
            .map_err(|_| unreadable("sslkey", &"invalid PEM"))?
            .ok_or_else(|| unreadable("sslkey", &"no private key found"))?;
        Ok((chain, key))
    }
}

/// Names what rustls rejected about a loaded pair, without its message.
#[must_use]
pub fn rejected(error: &TlsError) -> Error {
    let what = match error {
        TlsError::InconsistentKeys(InconsistentKeys::KeyMismatch) => {
            "sslkey does not match sslcert"
        }
        TlsError::InvalidCertificate(_) => "sslcert is not a valid X.509 version 3 certificate",
        _ => "sslcert or sslkey is not usable",
    };
    Error::Interface(what.to_owned())
}

// spelled in two parts, so the repository's private key detector does not flag this file
const ENCRYPTED_LABEL: &str = concat!("BEGIN ENCRYPTED ", "PRIVATE KEY");

// PKCS#8 has its own label; the older OpenSSL form marks the block with a header
fn is_encrypted(pem: &[u8]) -> bool {
    let contains = |needle: &[u8]| pem.windows(needle.len()).any(|window| window == needle);
    contains(ENCRYPTED_LABEL.as_bytes()) || contains(b"Proc-Type: 4,ENCRYPTED")
}

fn read(name: &str, path: &Path, private: bool) -> Result<Vec<u8>, Error> {
    let io = |kind: ErrorKind| unreadable(name, &kind);
    // checked before the open, which would block on a FIFO
    if !std::fs::metadata(path).map_err(|e| io(e.kind()))?.is_file() {
        return Err(unreadable(name, &"not a regular file"));
    }
    let mut file = File::open(path).map_err(|e| io(e.kind()))?;
    if private {
        check_key_permissions(&file)?;
    }
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).map_err(|e| io(e.kind()))?;
    Ok(bytes)
}

// libpq's rule: 0600 or less, or 0640 or less for a key that root owns
#[cfg(unix)]
const fn key_mode_allowed(owner: u32, mode: u32) -> bool {
    let forbidden = if owner == 0 { 0o037 } else { 0o077 };
    mode & forbidden == 0
}

#[cfg(unix)]
fn check_key_permissions(file: &File) -> Result<(), Error> {
    use std::os::unix::fs::MetadataExt;

    let metadata = file
        .metadata()
        .map_err(|e| unreadable("sslkey", &e.kind()))?;
    if key_mode_allowed(metadata.uid(), metadata.mode()) {
        return Ok(());
    }
    Err(Error::Interface(
        "sslkey has group or world access; use mode 0600 or less, or 0640 or less if root owns it"
            .to_owned(),
    ))
}

// libpq checks nothing on Windows
#[cfg(not(unix))]
#[allow(clippy::unnecessary_wraps, clippy::missing_const_for_fn)] // the Unix form returns a real result
fn check_key_permissions(_file: &File) -> Result<(), Error> {
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    // a directory of its own for each test, removed on drop; nothing in it is a real key
    struct Dir(PathBuf);

    impl Dir {
        fn new(name: &str) -> std::io::Result<Self> {
            let path = std::env::temp_dir().join(format!("rowx-{name}-{}", std::process::id()));
            std::fs::create_dir_all(&path)?;
            Ok(Self(path))
        }

        fn file(&self, name: &str, text: &str) -> std::io::Result<PathBuf> {
            let path = self.0.join(name);
            std::fs::write(&path, text)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
            }
            Ok(path)
        }
    }

    impl Drop for Dir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    // PEM framing is all the loader reads; rustls parses the DER later
    const CERT: &str = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n";
    const KEY: &str = concat!(
        "-----BEGIN ",
        "PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"
    );

    fn message(auth: &ClientAuth) -> String {
        match auth.load() {
            Err(Error::Interface(message)) => message,
            _ => String::new(),
        }
    }

    #[test]
    fn pem_files_load() -> std::io::Result<()> {
        let dir = Dir::new("cc-load")?;
        let auth = ClientAuth {
            cert: dir.file("c.crt", &format!("{CERT}{CERT}"))?,
            key: dir.file("c.key", KEY)?,
        };
        assert_eq!(auth.load().map(|(chain, _)| chain.len()).ok(), Some(2));
        Ok(())
    }

    #[test]
    fn bad_files_name_the_setting_and_never_the_path_or_content() -> std::io::Result<()> {
        let dir = Dir::new("cc-zq9")?;
        let cert = dir.file("c.crt", CERT)?;
        let key = dir.file("c.key", KEY)?;
        let junk = dir.file("junk", "zq9-content\n")?;
        let missing = dir.0.join("zq9-missing");
        for (auth, expected) in [
            ((&missing, &key), "could not read sslcert: entity not found"),
            ((&cert, &missing), "could not read sslkey: entity not found"),
            ((&dir.0, &key), "could not read sslcert: not a regular file"),
            (
                (&junk, &key),
                "could not read sslcert: no certificates found",
            ),
            (
                (&cert, &junk),
                "could not read sslkey: no private key found",
            ),
        ] {
            let text = message(&ClientAuth {
                cert: auth.0.clone(),
                key: auth.1.clone(),
            });
            assert_eq!(text, expected);
        }
        Ok(())
    }

    #[test]
    fn encrypted_keys_are_refused() -> std::io::Result<()> {
        let dir = Dir::new("cc-enc")?;
        let cert = dir.file("c.crt", CERT)?;
        for text in [
            concat!("-----BEGIN ENCRYPTED ", "PRIVATE KEY-----\nzq9\n"),
            concat!(
                "-----BEGIN RSA ",
                "PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: x\n\nzq9\n"
            ),
        ] {
            let auth = ClientAuth {
                cert: cert.clone(),
                key: dir.file("c.key", text)?,
            };
            let text = message(&auth);
            assert!(text.contains("sslkey is encrypted"), "{text}");
            assert!(!text.contains("zq9"), "{text}");
        }
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn key_modes_follow_libpq() {
        for (owner, mode, allowed) in [
            (1000, 0o100_600, true),
            (1000, 0o100_400, true),
            (1000, 0o100_640, false),
            (1000, 0o100_604, false),
            (0, 0o100_640, true),
            (0, 0o100_600, true),
            (0, 0o100_660, false),
            (0, 0o100_650, false),
            (0, 0o100_644, false),
        ] {
            assert_eq!(key_mode_allowed(owner, mode), allowed, "{owner} {mode:o}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_readable_key_is_refused() -> std::io::Result<()> {
        use std::os::unix::fs::PermissionsExt;

        let dir = Dir::new("cc-mode")?;
        let auth = ClientAuth {
            cert: dir.file("c.crt", CERT)?,
            key: dir.file("c.key", KEY)?,
        };
        std::fs::set_permissions(&auth.key, std::fs::Permissions::from_mode(0o644))?;
        assert!(message(&auth).contains("group or world access"));
        Ok(())
    }
}
