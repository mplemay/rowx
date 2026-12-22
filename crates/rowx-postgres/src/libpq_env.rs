//! libpq's `PG*` environment variables and password file, applied only when a caller asks for them.
//! An option that is already set is never replaced. No message here echoes a value.

use std::net::IpAddr;
use std::path::PathBuf;

use crate::dsn::{ConnectOptions, check_value};
use crate::error::Error;
use crate::pgpass::{self, PassFile};

/// The options with the environment applied, and what the caller should be warned about.
#[derive(Debug)]
pub struct Resolved {
    pub options: ConnectOptions,
    pub warning: Option<&'static str>,
}

// an error is a value that cannot be read, which matters only for a variable that is used
type Env<'a> = &'a dyn Fn(&str) -> Result<Option<String>, Error>;

// the variables that fill an option, with libpq's name for it
const MAPPED: [(&str, &str); 17] = [
    ("PGHOST", "host"),
    ("PGHOSTADDR", "hostaddr"),
    ("PGPORT", "port"),
    ("PGDATABASE", "dbname"),
    ("PGUSER", "user"),
    ("PGPASSWORD", "password"),
    ("PGOPTIONS", "options"),
    ("PGAPPNAME", "application_name"),
    ("PGCONNECT_TIMEOUT", "connect_timeout"),
    ("PGSSLMODE", "sslmode"),
    ("PGSSLROOTCERT", "sslrootcert"),
    ("PGSSLCERT", "sslcert"),
    ("PGSSLKEY", "sslkey"),
    ("PGCHANNELBINDING", "channel_binding"),
    ("PGTARGETSESSIONATTRS", "target_session_attrs"),
    ("PGLOADBALANCEHOSTS", "load_balance_hosts"),
    // deprecated by libpq, and read only when nothing else names a mode
    ("PGREQUIRESSL", "requiressl"),
];

// variables rowx cannot honour, with libpq's name and the values that ask for what rowx does anyway.
// An option spelled in the DSN under that name wins, like any other
const LIMITED: [(&str, &str, &[&str]); 13] = [
    ("PGSERVICE", "service", &[]),
    ("PGSSLCRL", "sslcrl", &[]),
    ("PGSSLCRLDIR", "sslcrldir", &[]),
    ("PGREQUIREPEER", "requirepeer", &[]),
    ("PGREQUIREAUTH", "require_auth", &[]),
    ("PGSSLNEGOTIATION", "sslnegotiation", &["postgres"]),
    ("PGSSLSNI", "sslsni", &["1"]),
    ("PGSSLCERTMODE", "sslcertmode", &["allow"]),
    ("PGGSSENCMODE", "gssencmode", &["disable", "prefer"]),
    (
        "PGSSLMINPROTOCOLVERSION",
        "ssl_min_protocol_version",
        &["TLSv1", "TLSv1.1", "TLSv1.2"],
    ),
    (
        "PGSSLMAXPROTOCOLVERSION",
        "ssl_max_protocol_version",
        &["TLSv1.3"],
    ),
    ("PGMINPROTOCOLVERSION", "min_protocol_version", &["3.0"]),
    (
        "PGCLIENTENCODING",
        "client_encoding",
        &["UTF8", "UTF-8", "UNICODE"],
    ),
];

fn refused(name: &str, why: &str) -> Error {
    Error::Interface(format!("environment variable {name}: {why}"))
}

fn has_extra(options: &ConnectOptions, key: &str) -> bool {
    options.extra.iter().any(|(k, _)| k == key)
}

fn is_unset(options: &ConnectOptions, key: &str) -> bool {
    match key {
        // one address: a DSN that names either is not redirected by the other's variable
        "host" | "hostaddr" => {
            options.host.is_none() && !has_extra(options, "host") && !has_extra(options, "hostaddr")
        }
        "port" => options.port.is_none() && !has_extra(options, "port"),
        "dbname" => options.database.is_none(),
        "user" => options.user.is_none(),
        "password" => options.password.is_none(),
        "options" => options.server_settings.is_empty() && !has_extra(options, "options"),
        "application_name" => options.application_name.is_none(),
        "connect_timeout" => options.connect_timeout.is_none(),
        "sslmode" | "requiressl" => options.sslmode.is_none(),
        "sslrootcert" => options.sslrootcert.is_none(),
        "sslcert" => options.sslcert.is_none(),
        "sslkey" => options.sslkey.is_none(),
        "channel_binding" => options.channel_binding.is_none(),
        other => !has_extra(options, other),
    }
}

// the accepted spellings of the keys that only tokio-postgres reads, which would not name the variable
fn accepts(key: &str, value: &str) -> bool {
    match key {
        "hostaddr" => value.split(',').all(|a| a.parse::<IpAddr>().is_ok()),
        "target_session_attrs" => matches!(value, "any" | "read-write" | "read-only"),
        "load_balance_hosts" => matches!(value, "disable" | "random"),
        // libpq would switch to the system roots and verify the host, which rowx does not do
        "sslrootcert" => value != "system",
        _ => true,
    }
}

fn fill(options: &ConnectOptions, env: Env<'_>) -> Result<ConnectOptions, Error> {
    let get = |name: &str| env(name).map(|v| v.filter(|v| !v.is_empty()));
    let mut out = options.clone();
    for (name, key) in MAPPED {
        // `PGSSLMODE` came first in the table, and takes precedence over `PGREQUIRESSL`
        if !is_unset(options, key) || (key == "requiressl" && out.sslmode.is_some()) {
            continue;
        }
        let Some(value) = get(name)? else {
            continue;
        };
        check_value(name, &value)?;
        if !accepts(key, &value) {
            return Err(refused(name, "unsupported value"));
        }
        if key == "requiressl" {
            if value.starts_with('1') {
                out.sslmode = Some("require".to_owned());
            }
            continue;
        }
        out.apply(key, value)
            .map_err(|_| refused(name, "unsupported value"))?;
    }
    for (name, key, allowed) in LIMITED {
        if has_extra(options, key) {
            continue;
        }
        let Some(value) = get(name)? else {
            continue;
        };
        if allowed.iter().any(|a| a.eq_ignore_ascii_case(&value)) {
            continue;
        }
        // with no certificate to send, `disable` is what happens
        if key == "sslcertmode" && value == "disable" && out.sslcert.is_none() {
            continue;
        }
        return Err(refused(
            name,
            "rowx cannot honour it; unset it or use a supported value",
        ));
    }
    Ok(out)
}

fn list<'a>(typed: Option<&'a str>, options: &'a ConnectOptions, key: &str) -> Vec<&'a str> {
    typed
        .or_else(|| {
            options
                .extra
                .iter()
                .find(|(k, _)| k == key)
                .map(|(_, v)| v.as_str())
        })
        .map_or_else(Vec::new, |v| v.split(',').collect())
}

// the default socket directory is fixed when libpq is built; these are the two in common use
fn host_names(host: &str) -> Vec<&str> {
    match host {
        "" => vec!["localhost"],
        "/tmp" | "/var/run/postgresql" => vec!["localhost", host],
        _ => vec![host],
    }
}

// libpq looks each host up on its own. There is one password here, so they have to agree
fn password_for(
    options: &ConnectOptions,
    contents: &[u8],
    username: &dyn Fn() -> Option<String>,
) -> Result<Option<String>, Error> {
    let given = |value: &Option<String>| value.clone().filter(|v| !v.is_empty());
    let Some(user) = given(&options.user).or_else(username) else {
        return Ok(None);
    };
    let database = given(&options.database).unwrap_or_else(|| user.clone());
    let hosts = list(options.host.as_deref(), options, "host");
    let addresses = list(None, options, "hostaddr");
    let typed_port = options.port.map(|p| p.to_string());
    let ports = list(typed_port.as_deref(), options, "port");

    let mut answers = (0..hosts.len().max(addresses.len()).max(1)).map(|i| {
        let host = hosts
            .get(i)
            .filter(|h| !h.is_empty())
            .or_else(|| addresses.get(i))
            .copied()
            .unwrap_or_default();
        let port = ports
            .get(i)
            .or_else(|| ports.first())
            .copied()
            .filter(|p| !p.is_empty())
            .unwrap_or("5432");
        pgpass::find(contents, &host_names(host), port, &database, &user).filter(|p| !p.is_empty())
    });
    let first = answers.next().flatten();
    if answers.any(|other| other != first) {
        return Err(Error::Interface(
            "the password file gives the hosts different passwords; pass one as `password`"
                .to_owned(),
        ));
    }
    first
        .map(|bytes| {
            String::from_utf8(bytes).map_err(|_| {
                Error::Interface("the password in the password file is not UTF-8".to_owned())
            })
        })
        .transpose()
}

/// Fills the unset options from the environment `env` reads, then an unset or empty password from
/// the password file. `username` names the user that a connection without one logs in as.
///
/// # Errors
/// `Interface` for a variable with an unusable value or one rowx cannot honour, and for password
/// file entries that cannot be used.
pub fn resolve(
    options: &ConnectOptions,
    env: Env<'_>,
    username: &dyn Fn() -> Option<String>,
) -> Result<Resolved, Error> {
    let mut out = fill(options, env)?;
    let mut warning = None;
    if out.password.as_deref().is_none_or(str::is_empty) {
        let path = match env("PGPASSFILE")?.filter(|v| !v.is_empty()) {
            Some(path) => Some(PathBuf::from(path)),
            None => pgpass::default_path(env)?,
        };
        match path.map(|p| pgpass::read(&p)) {
            Some(PassFile::Contents(contents)) => {
                if let Some(password) = password_for(&out, &contents.0, username)? {
                    out.password = Some(password);
                }
            }
            Some(PassFile::Ignored(reason)) => warning = Some(reason),
            Some(PassFile::Missing) | None => {}
        }
    }
    out.validate().map_err(|e| out.redact_error(e))?;
    Ok(Resolved {
        options: out,
        warning,
    })
}

impl ConnectOptions {
    /// `resolve`, naming the user the way tokio-postgres does when none is given.
    ///
    /// # Errors
    /// As `resolve`.
    pub fn with_libpq_env(&self, env: Env<'_>) -> Result<Resolved, Error> {
        resolve(self, env, &|| whoami::username().ok())
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::path::Path;
    use std::time::Duration;

    use super::*;

    fn run(dsn: &str, vars: &[(&str, &str)]) -> Result<ConnectOptions, Error> {
        let vars: HashMap<&str, &str> = vars.iter().copied().collect();
        let options = ConnectOptions::from_dsn_as_written(dsn)?;
        resolve(
            &options,
            &|name| Ok(vars.get(name).map(ToString::to_string)),
            &|| Some("osuser".to_owned()),
        )
        .map(|r| r.options)
    }

    fn message(dsn: &str, vars: &[(&str, &str)]) -> String {
        match run(dsn, vars) {
            Err(Error::Interface(message)) => message,
            _ => String::new(),
        }
    }

    const EVERYTHING: &[(&str, &str)] = &[
        ("PGHOST", "envhost"),
        ("PGPORT", "6000"),
        ("PGDATABASE", "envdb"),
        ("PGUSER", "envuser"),
        ("PGPASSWORD", "envpw"),
        ("PGOPTIONS", "-c work_mem=1MB"),
        ("PGAPPNAME", "envapp"),
        ("PGCONNECT_TIMEOUT", "7"),
        ("PGSSLMODE", "verify-full"),
        ("PGSSLROOTCERT", "/env/ca"),
        ("PGSSLCERT", "/env/crt"),
        ("PGSSLKEY", "/env/key"),
        ("PGCHANNELBINDING", "require"),
        ("PGTARGETSESSIONATTRS", "read-write"),
        ("PGLOADBALANCEHOSTS", "random"),
    ];

    #[test]
    fn the_environment_fills_every_unset_option() -> Result<(), Error> {
        let opts = run("", EVERYTHING)?;
        assert_eq!(opts.host.as_deref(), Some("envhost"));
        assert_eq!(opts.port, Some(6000));
        assert_eq!(opts.database.as_deref(), Some("envdb"));
        assert_eq!(opts.user.as_deref(), Some("envuser"));
        assert_eq!(opts.password.as_deref(), Some("envpw"));
        assert_eq!(
            opts.server_settings,
            vec![("work_mem".to_owned(), "1MB".to_owned())]
        );
        assert_eq!(opts.application_name.as_deref(), Some("envapp"));
        assert_eq!(opts.connect_timeout, Some(Duration::from_secs(7)));
        assert_eq!(opts.sslmode.as_deref(), Some("verify-full"));
        assert_eq!(opts.sslrootcert.as_deref(), Some("/env/ca"));
        assert_eq!(opts.sslcert.as_deref(), Some("/env/crt"));
        assert_eq!(opts.sslkey.as_deref(), Some("/env/key"));
        assert_eq!(opts.channel_binding.as_deref(), Some("require"));
        assert_eq!(
            opts.extra,
            vec![
                ("target_session_attrs".to_owned(), "read-write".to_owned()),
                ("load_balance_hosts".to_owned(), "random".to_owned()),
            ]
        );
        opts.build()?;
        Ok(())
    }

    #[test]
    fn what_the_dsn_spells_beats_the_environment() -> Result<(), Error> {
        let dsn = "host=h port=1 dbname=d user=u password=p options='-c timezone=UTC' application_name=a \
                   connect_timeout=2 sslmode=disable sslrootcert=/ca sslcert=/crt sslkey=/key \
                   channel_binding=disable target_session_attrs=any load_balance_hosts=disable";
        let expected = ConnectOptions::from_dsn_as_written(dsn)?;
        assert_eq!(run(dsn, EVERYTHING)?, expected);
        // an invalid variable is not read at all when the DSN has the option
        assert_eq!(
            run(dsn, &[("PGSSLMODE", "allow"), ("PGPORT", "zz")])?,
            expected
        );
        Ok(())
    }

    #[test]
    fn a_url_without_a_port_takes_the_environment_one() -> Result<(), Error> {
        for (dsn, port) in [
            ("postgres://u@h/db", Some(6000)),
            ("postgres://u:p@[::1]/db", Some(6000)),
            ("postgresql://u@h:5432/db", Some(5432)),
            ("postgresql://u@[::1]:7/db", Some(7)),
            ("postgresql://u@h/db?port=8", Some(8)),
        ] {
            assert_eq!(run(dsn, &[("PGPORT", "6000")])?.port, port, "{dsn}");
        }
        // the parse that does not read the environment is unchanged
        assert_eq!(
            ConnectOptions::from_dsn("postgres://u@h/db")?.port,
            Some(5432)
        );
        Ok(())
    }

    #[test]
    fn an_explicit_zero_timeout_and_empty_value_are_kept() -> Result<(), Error> {
        let vars = [("PGCONNECT_TIMEOUT", "7"), ("PGSSLCERT", "/env/crt")];
        let opts = run("host=h connect_timeout=0 sslcert=''", &vars)?;
        assert_eq!(opts.connect_timeout, Some(Duration::ZERO));
        assert_eq!(opts.sslcert.as_deref(), Some(""));
        Ok(())
    }

    #[test]
    fn explicitly_empty_options_beat_the_environment() -> Result<(), Error> {
        let vars = [("PGOPTIONS", "-c search_path=other")];
        for dsn in ["options=''", "options=' '", "postgresql://h/db?options="] {
            let opts = run(dsn, &vars)?;
            assert!(opts.server_settings.is_empty(), "{dsn}");
            opts.build()?;
        }
        assert_eq!(run("", &vars)?.server_settings.len(), 1);
        Ok(())
    }

    #[test]
    fn a_dsn_address_is_not_redirected() -> Result<(), Error> {
        let vars = [("PGHOSTADDR", "10.0.0.9"), ("PGHOST", "envhost")];
        let opts = run("host=h", &vars)?;
        assert_eq!((opts.host.as_deref(), opts.extra.len()), (Some("h"), 0));
        let opts = run("hostaddr=127.0.0.1", &vars)?;
        assert_eq!(opts.host, None);
        assert_eq!(run("", &vars)?.host.as_deref(), Some("envhost"));
        Ok(())
    }

    #[test]
    fn empty_variables_are_unset() -> Result<(), Error> {
        let empty: Vec<(&str, &str)> = MAPPED
            .iter()
            .map(|(name, _)| (*name, ""))
            .chain(LIMITED.iter().map(|(name, _, _)| (*name, "")))
            .collect();
        assert_eq!(run("", &empty)?, ConnectOptions::default());
        Ok(())
    }

    #[test]
    fn requiressl_means_require_only_without_sslmode() -> Result<(), Error> {
        assert_eq!(
            run("", &[("PGREQUIRESSL", "1")])?.sslmode.as_deref(),
            Some("require")
        );
        assert_eq!(run("", &[("PGREQUIRESSL", "0")])?.sslmode, None);
        let both = [("PGREQUIRESSL", "1"), ("PGSSLMODE", "verify-ca")];
        assert_eq!(run("", &both)?.sslmode.as_deref(), Some("verify-ca"));
        let kept = run("sslmode=disable", &[("PGREQUIRESSL", "1")])?;
        assert_eq!(kept.sslmode.as_deref(), Some("disable"));
        Ok(())
    }

    #[test]
    fn unusable_values_name_the_variable_and_never_the_value() {
        for (name, value) in [
            ("PGPORT", "zq9"),
            ("PGCONNECT_TIMEOUT", "zq9"),
            ("PGSSLMODE", "allow"),
            ("PGSSLMODE", "zq9"),
            ("PGCHANNELBINDING", "zq9"),
            ("PGHOSTADDR", "zq9"),
            ("PGTARGETSESSIONATTRS", "primary"),
            ("PGLOADBALANCEHOSTS", "zq9"),
            ("PGSSLROOTCERT", "system"),
            ("PGOPTIONS", "-c zq9"),
            ("PGUSER", "zq9\u{1}"),
        ] {
            let text = message("", &[(name, value)]);
            assert!(text.contains(name), "{name} {value}: {text}");
            assert!(!text.contains("zq9"), "{text}");
        }
    }

    #[test]
    fn variables_rowx_cannot_honour_are_errors() {
        for (name, value) in [
            ("PGSERVICE", "zq9"),
            ("PGSSLCRL", "zq9"),
            ("PGSSLCRLDIR", "zq9"),
            ("PGREQUIREPEER", "zq9"),
            ("PGREQUIREAUTH", "scram-sha-256"),
            ("PGSSLNEGOTIATION", "direct"),
            ("PGSSLSNI", "0"),
            ("PGSSLCERTMODE", "require"),
            ("PGGSSENCMODE", "require"),
            ("PGSSLMINPROTOCOLVERSION", "TLSv1.3"),
            ("PGSSLMAXPROTOCOLVERSION", "TLSv1.2"),
            ("PGMINPROTOCOLVERSION", "3.2"),
            ("PGCLIENTENCODING", "LATIN1"),
        ] {
            let text = message("", &[(name, value)]);
            assert!(
                text.contains(name) && text.contains("cannot honour"),
                "{name}: {text}"
            );
            assert!(!text.contains("zq9"), "{text}");
        }
    }

    #[test]
    fn values_that_ask_for_the_default_behaviour_pass() -> Result<(), Error> {
        let vars = [
            ("PGSSLNEGOTIATION", "postgres"),
            ("PGSSLSNI", "1"),
            ("PGSSLCERTMODE", "disable"),
            ("PGGSSENCMODE", "prefer"),
            ("PGSSLMINPROTOCOLVERSION", "tlsv1.2"),
            ("PGSSLMAXPROTOCOLVERSION", "TLSv1.3"),
            ("PGMINPROTOCOLVERSION", "3.0"),
            ("PGCLIENTENCODING", "utf8"),
            ("PGTZ", "UTC"),
            ("PGDATESTYLE", "ISO"),
        ];
        assert_eq!(run("", &vars)?, ConnectOptions::default());
        assert!(message("sslcert=/c", &[("PGSSLCERTMODE", "disable")]).contains("PGSSLCERTMODE"));
        assert_eq!(
            run("sslnegotiation=postgres", &[("PGSSLNEGOTIATION", "direct")])?
                .extra
                .len(),
            1
        );
        Ok(())
    }

    #[test]
    fn a_combination_from_the_environment_is_validated() {
        let vars = [("PGCHANNELBINDING", "require")];
        assert!(message("sslmode=disable", &vars).contains("channel_binding"));
    }

    struct PassDir(PathBuf);

    impl PassDir {
        fn new(name: &str, contents: &str) -> std::io::Result<Self> {
            let dir = std::env::temp_dir().join(format!("rowx-{name}-{}", std::process::id()));
            std::fs::create_dir_all(&dir)?;
            let path = dir.join("pgpass");
            std::fs::write(&path, contents)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
            }
            Ok(Self(dir))
        }

        fn path(&self) -> String {
            self.0.join("pgpass").display().to_string()
        }
    }

    impl Drop for PassDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn password(file: &str, dsn: &str) -> Result<Option<String>, Error> {
        run(dsn, &[("PGPASSFILE", file)]).map(|o| o.password)
    }

    #[test]
    fn the_password_file_is_the_last_source() -> Result<(), Box<dyn std::error::Error>> {
        let dir = PassDir::new("env-order", "*:*:*:*:filepw\n")?;
        let file = dir.path();
        assert_eq!(password(&file, "host=h")?.as_deref(), Some("filepw"));
        assert_eq!(password(&file, "host=h password=p")?.as_deref(), Some("p"));
        // an empty password is no password
        assert_eq!(
            password(&file, "host=h password=''")?.as_deref(),
            Some("filepw")
        );
        let both = run("host=h", &[("PGPASSFILE", &file), ("PGPASSWORD", "envpw")])?;
        assert_eq!(both.password.as_deref(), Some("envpw"));
        assert_eq!(password("/nonexistent/pgpass", "host=h")?, None);
        Ok(())
    }

    #[test]
    fn the_password_file_matches_the_resolved_target() -> Result<(), Box<dyn std::error::Error>> {
        let dir = PassDir::new(
            "env-match",
            "localhost:5432:osuser:osuser:local\n\
             10.0.0.1:5432:d:u:address\n\
             h:6000:d:u:ported\n\
             /srv/sock:5432:d:u:socket\n",
        )?;
        let file = dir.path();
        for (dsn, expected) in [
            ("", Some("local")),
            ("host=/tmp", Some("local")),
            ("host=/var/run/postgresql", Some("local")),
            ("hostaddr=10.0.0.1 dbname=d user=u", Some("address")),
            ("host=h port=6000 dbname=d user=u", Some("ported")),
            ("host=h dbname=d user=u", None),
            ("host=/srv/sock dbname=d user=u", Some("socket")),
            ("host=localhost dbname=d user=u", None),
        ] {
            assert_eq!(password(&file, dsn)?.as_deref(), expected, "{dsn}");
        }
        let from_env = run(
            "",
            &[
                ("PGPASSFILE", &file),
                ("PGHOST", "h"),
                ("PGPORT", "6000"),
                ("PGDATABASE", "d"),
                ("PGUSER", "u"),
            ],
        )?;
        assert_eq!(from_env.password.as_deref(), Some("ported"));
        Ok(())
    }

    #[test]
    fn several_hosts_must_agree_on_the_password() -> Result<(), Box<dyn std::error::Error>> {
        let dir = PassDir::new("env-hosts", "a:1:d:u:same\nb:2:d:u:same\nc:5432:d:u:zq9\n")?;
        let file = dir.path();
        assert_eq!(
            password(&file, "postgres://u@a:1,b:2/d")?.as_deref(),
            Some("same")
        );
        for dsn in [
            "host=a,c port=1,5432 dbname=d user=u",
            "host=c,nowhere dbname=d user=u",
        ] {
            let text = match password(&file, dsn) {
                Err(Error::Interface(message)) => message,
                _ => String::new(),
            };
            assert!(text.contains("different passwords"), "{dsn}: {text}");
            assert!(!text.contains("zq9"), "{text}");
        }
        Ok(())
    }

    #[test]
    fn the_default_file_is_under_the_given_home() -> std::io::Result<()> {
        let dir = PassDir::new("env-home", "")?;
        let relative: &Path = if cfg!(windows) {
            Path::new("postgresql/pgpass.conf")
        } else {
            Path::new(".pgpass")
        };
        let path = dir.0.join(relative);
        std::fs::create_dir_all(path.parent().unwrap_or(&dir.0))?;
        // the copy carries the 0600 mode to the default name
        std::fs::copy(dir.path(), &path)?;
        std::fs::write(&path, "*:*:*:*:homepw\n")?;
        let home = dir.0.display().to_string();
        let found = run("host=h", &[("HOME", &home), ("APPDATA", &home)]);
        assert_eq!(
            found.ok().and_then(|o| o.password).as_deref(),
            Some("homepw")
        );
        Ok(())
    }
}
