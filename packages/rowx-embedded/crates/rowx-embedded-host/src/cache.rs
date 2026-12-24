// The engine keeps its compiled (AOT) artifacts in a user-wide cache that `oliphaunt-wasix =0.3.2` guards with
// in-process mutexes only: it deletes a file that has no receipt yet, and deletes a file before replacing it, so two
// processes filling an empty cache delete each other's files. Every engine open therefore runs under a file lock. It
// loads all the artifacts it will ever need (extensions included), so nothing later needs the lock.
//
// Opens that may write the cache hold the lock exclusively. Once a full cold open has recorded the files it left
// behind, and they are all still unchanged, the engine only reads them, so later opens share the lock.

use std::fmt::Write as _;
use std::fs::{self, File};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::UNIX_EPOCH;

use directories::ProjectDirs;

use crate::runtime;

const ARTIFACT_DIR: &str = "wasmer-aot";
const STATE_DIR: &str = "rowx-embedded";
const LOCK_FILE: &str = "artifacts.lock";

// whether this process has opened an engine: from then on the engine skips the modules it already holds in memory, so
// a later open no longer shows which files a fresh process needs
static OPENED: AtomicBool = AtomicBool::new(false);

/// Runs `open`, which opens an engine, while no other process can be replacing the artifacts it loads.
///
/// `loads_everything` says that this open also runs initdb, and so loads every artifact any open can need.
///
/// # Errors
/// Only those of `open`: without a usable cache directory or file locks it runs unlocked.
pub fn guarded<T, E>(loads_everything: bool, open: impl FnOnce() -> Result<T, E>) -> Result<T, E> {
    // the same lookup the engine makes for its cache
    let Some(dirs) = ProjectDirs::from("dev", "oliphaunt-wasix", "oliphaunt-wasix") else {
        return open();
    };
    ArtifactCache {
        root: dirs.cache_dir(),
        opened: &OPENED,
    }
    .guarded(loads_everything, open)
}

// unlocks explicitly: a child forked during an open shares the descriptor, so closing ours would not release it
struct Held(File);

impl Drop for Held {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

struct ArtifactCache<'a> {
    root: &'a Path,
    opened: &'a AtomicBool,
}

impl ArtifactCache<'_> {
    fn guarded<T, E>(
        &self,
        loads_everything: bool,
        open: impl FnOnce() -> Result<T, E>,
    ) -> Result<T, E> {
        let lock = self
            .lock()
            .inspect_err(|error| {
                crate::log(&format!(
                    "starting without the artifact cache lock: {error}"
                ));
            })
            .ok();
        let result = open();
        if result.is_ok()
            && !self.opened.swap(true, Ordering::SeqCst)
            && loads_everything
            && matches!(lock, Some((_, false)))
            && let Err(error) = self.record()
        {
            crate::log(&format!("cannot record the artifact cache: {error}"));
        }
        result
    }

    // the held lock and whether it is shared (the cache is complete); the kernel drops it if the process dies
    fn lock(&self) -> io::Result<(Held, bool)> {
        let state = self.root.join(STATE_DIR);
        fs::create_dir_all(&state)?;
        let held = Held(
            File::options()
                .read(true)
                .write(true)
                .create(true)
                .truncate(false)
                .open(state.join(LOCK_FILE))?,
        );
        loop {
            held.0.lock_shared()?;
            if self.is_complete() {
                return Ok((held, true));
            }
            // never upgrade in place: two holders of a shared lock would wait for each other
            held.0.unlock()?;
            held.0.lock()?;
            if !self.is_complete() {
                return Ok((held, false));
            }
            // another process filled the cache while this one waited: share it instead of starting one at a time
            held.0.unlock()?;
        }
    }

    // one record per build, because another build loads other artifacts from the same cache
    fn record_path(&self) -> PathBuf {
        let wasm = runtime::wasm_sha256().unwrap_or_default();
        self.root.join(STATE_DIR).join(format!(
            "{}-{}-{wasm}.complete",
            env!("CARGO_PKG_VERSION"),
            runtime::runtime_version()
        ))
    }

    fn is_complete(&self) -> bool {
        fs::read_to_string(self.record_path()).is_ok_and(|record| {
            !record.is_empty()
                && record.lines().all(|line| {
                    line.split_once('\t').is_some_and(|(stamp, path)| {
                        self::stamp(&self.root.join(path)).is_ok_and(|now| now == stamp)
                    })
                })
        })
    }

    // lists every artifact file with its size and modification time, so a removed or rewritten one is noticed
    fn record(&self) -> io::Result<()> {
        let mut record = String::new();
        for target in fs::read_dir(self.root.join(ARTIFACT_DIR))? {
            for entry in fs::read_dir(target?.path())? {
                let path = entry?.path();
                // a temporary file left by a killed process
                if path.extension().is_some_and(|extension| extension == "tmp") {
                    continue;
                }
                if let Ok(relative) = path.strip_prefix(self.root) {
                    let _ = writeln!(record, "{}\t{}", stamp(&path)?, relative.display());
                }
            }
        }
        let target = self.record_path();
        let temporary = target.with_extension("tmp");
        fs::write(&temporary, record)?;
        fs::rename(temporary, target)
    }
}

fn stamp(path: &Path) -> io::Result<String> {
    let metadata = fs::metadata(path)?;
    let modified = metadata
        .modified()?
        .duration_since(UNIX_EPOCH)
        .map_err(io::Error::other)?;
    Ok(format!("{} {}", metadata.len(), modified.as_nanos()))
}

#[cfg(test)]
mod tests {
    use std::sync::mpsc::channel;
    use std::thread;
    use std::time::Duration;

    use super::*;

    const WAIT: Duration = Duration::from_secs(30);

    // stands for an engine open: writes one artifact, as a cold open does
    fn fill(root: &Path) -> io::Result<()> {
        let target = root.join(ARTIFACT_DIR).join("target");
        fs::create_dir_all(&target)?;
        fs::write(target.join("module.bin"), "compiled")
    }

    // whether another process could take the lock now, shared or exclusive
    fn free(root: &Path) -> io::Result<(bool, bool)> {
        let file = File::open(root.join(STATE_DIR).join(LOCK_FILE))?;
        let shared = file.try_lock_shared().is_ok();
        file.unlock()?;
        let exclusive = file.try_lock().is_ok();
        file.unlock()?;
        Ok((shared, exclusive))
    }

    fn open(root: &Path, opened: &AtomicBool, loads_everything: bool) -> io::Result<(bool, bool)> {
        ArtifactCache { root, opened }.guarded(loads_everything, || {
            let held = free(root)?;
            fill_if_missing(root)?;
            Ok(held)
        })
    }

    fn fill_if_missing(root: &Path) -> io::Result<()> {
        if root.join(ARTIFACT_DIR).join("target/module.bin").exists() {
            return Ok(());
        }
        fill(root)
    }

    const EXCLUSIVE: (bool, bool) = (false, false);
    const SHARED: (bool, bool) = (true, false);

    #[test]
    fn a_cold_open_is_exclusive_and_later_opens_share_the_lock() -> io::Result<()> {
        let base = tempfile::tempdir()?;
        let root = base.path();
        assert_eq!(open(root, &AtomicBool::new(false), true)?, EXCLUSIVE);
        assert_eq!(free(root)?, (true, true));
        assert_eq!(open(root, &AtomicBool::new(false), true)?, SHARED);
        Ok(())
    }

    #[test]
    fn a_missing_or_rewritten_artifact_makes_the_next_open_exclusive() -> io::Result<()> {
        let base = tempfile::tempdir()?;
        let root = base.path();
        let artifact = root.join(ARTIFACT_DIR).join("target/module.bin");
        open(root, &AtomicBool::new(false), true)?;
        fs::write(&artifact, "compiled again")?;
        assert_eq!(open(root, &AtomicBool::new(false), true)?, EXCLUSIVE);
        assert_eq!(open(root, &AtomicBool::new(false), true)?, SHARED);
        fs::remove_file(&artifact)?;
        assert_eq!(open(root, &AtomicBool::new(false), true)?, EXCLUSIVE);
        Ok(())
    }

    #[test]
    fn only_a_first_full_successful_open_records_the_cache() -> io::Result<()> {
        let base = tempfile::tempdir()?;
        let root = base.path();
        // no initdb, so not every artifact is there
        open(root, &AtomicBool::new(false), false)?;
        // a later open of a process skips the modules it already holds
        open(root, &AtomicBool::new(true), true)?;
        let failed: io::Result<()> = ArtifactCache {
            root,
            opened: &AtomicBool::new(false),
        }
        .guarded(true, || Err(io::Error::other("no engine")));
        assert!(failed.is_err());
        assert_eq!(free(root)?, (true, true));
        assert_eq!(open(root, &AtomicBool::new(false), true)?, EXCLUSIVE);
        Ok(())
    }

    #[test]
    fn an_open_waits_for_a_cold_one_and_then_shares_the_cache() -> io::Result<()> {
        let base = tempfile::tempdir()?;
        let root = base.path();
        let (entered_tx, entered) = channel();
        let (release, wait) = channel::<()>();
        thread::scope(|scope| {
            let first = scope.spawn(move || {
                ArtifactCache {
                    root,
                    opened: &AtomicBool::new(false),
                }
                .guarded(true, || {
                    fill(root)?;
                    entered_tx.send(()).map_err(io::Error::other)?;
                    wait.recv_timeout(WAIT).map_err(io::Error::other)
                })
            });
            entered.recv_timeout(WAIT).map_err(io::Error::other)?;
            let second = scope.spawn(|| open(root, &AtomicBool::new(false), true));
            release.send(()).map_err(io::Error::other)?;
            assert!(first.join().is_ok_and(|result| result.is_ok()));
            let held = second.join().map_err(|_| io::Error::other("a panic"))??;
            assert_eq!(held, SHARED);
            Ok(())
        })
    }

    #[test]
    fn an_open_runs_when_the_cache_directory_cannot_be_created() -> io::Result<()> {
        let base = tempfile::tempdir()?;
        let root = base.path().join("not-a-directory");
        fs::write(&root, "a file")?;
        let value: io::Result<u8> = ArtifactCache {
            root: &root,
            opened: &AtomicBool::new(false),
        }
        .guarded(true, || Ok(7));
        assert_eq!(value?, 7);
        Ok(())
    }
}
