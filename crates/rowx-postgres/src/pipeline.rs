//! Statements in flight together on one connection.
//!
//! The pipeline holds the connection's claim, so nothing else runs on the connection while it is
//! open. Every statement carries its own `Sync`, so outside a transaction a failed one does not
//! affect its neighbours.

use std::future::Future;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

use rowx_core::cancel::Backend;
use rowx_core::error::CoreError;
use rowx_core::state::Claim;
use tokio::sync::{oneshot, watch};

use crate::cancel::Cancel;
use crate::conn::{changes_session, is_copy, opens_transaction};
use crate::error::Error;
use crate::exec::{self, Encode, Fetched, MaySend, Response, Retrier, Shape};
use crate::stmt_cache::StmtCache;
use tokio_postgres::{Client, Statement};

// a cancel request only stops the statement running when it arrives, so it is resent
const RECANCEL_EVERY: Duration = Duration::from_millis(100);

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Stage {
    #[default]
    Open,
    // no more statements are accepted
    Ended,
    // and whatever has not finished is not to be sent, or is to be cancelled
    Torn,
}

#[derive(Debug, Default, Clone, Copy)]
struct Scope {
    // statements submitted and not yet finished, and those of them a caller still waits for
    running: usize,
    waited: usize,
    stage: Stage,
    failed: bool,
    released: bool,
}

/// Shuts a pipeline down from outside: what is unsent stays unsent, and what runs is cancelled.
#[derive(Debug, Clone)]
pub struct Teardown(Arc<watch::Sender<Scope>>);

impl Teardown {
    pub fn run(&self) {
        self.0.send_modify(|scope| scope.stage = Stage::Torn);
    }
}

// one submitted statement as its caller and its task see it
#[derive(Debug)]
struct Entry {
    scope: Arc<watch::Sender<Scope>>,
    abandoned: AtomicBool,
    // the caller is no longer counted in `waited`
    left: AtomicBool,
}

impl Entry {
    fn leave(&self, scope: &mut Scope) {
        if !self.left.swap(true, Ordering::AcqRel) {
            scope.waited -= 1;
        }
    }
}

/// Lets a caller say that it no longer waits.
#[derive(Debug, Clone)]
pub struct Abandon(Arc<Entry>);

impl Abandon {
    /// The statement is not sent if it has not been yet. One that was sent is left to run, since a
    /// cancel request would stop whichever statement the server is on; it is cancelled only once
    /// the pipeline has ended and nothing in it is waited for.
    pub fn abandon(&self) {
        self.0.scope.send_if_modified(|scope| {
            if self.0.left.load(Ordering::Acquire) {
                return false;
            }
            self.0.abandoned.store(true, Ordering::Release);
            self.0.leave(scope);
            scope.failed = true;
            true
        });
    }
}

/// A submitted statement; dropping it before it resolves abandons it.
#[derive(Debug)]
pub struct Call<T, E = Error> {
    result: oneshot::Receiver<Result<T, E>>,
    abandon: Abandon,
}

impl<T, E: From<Error>> Call<T, E> {
    #[must_use]
    pub fn abandon_handle(&self) -> Abandon {
        self.abandon.clone()
    }

    /// # Errors
    /// The error of the submitted work, or `Interface` when its task died.
    pub async fn wait(mut self) -> Result<T, E> {
        (&mut self.result).await.unwrap_or_else(|_| {
            Err(Error::Interface("the operation task stopped".to_owned()).into())
        })
    }
}

impl<T, E> Drop for Call<T, E> {
    fn drop(&mut self) {
        self.abandon.abandon();
    }
}

// counts the statement out however its task ends
struct Running {
    entry: Arc<Entry>,
    failed: bool,
}

impl Drop for Running {
    fn drop(&mut self) {
        self.entry.scope.send_modify(|scope| {
            scope.running -= 1;
            self.entry.leave(scope);
            scope.failed |= self.failed;
        });
    }
}

// the predecessor drops its sender once it has sent, which is when this one may
type Turn = oneshot::Receiver<()>;

// one kind of statement: a trait rather than an async closure, whose future cannot be named `Send`
trait Request: Sync {
    type Output: Send;

    // prepares and sends; the response is read by what this returns
    fn send(
        &self,
        client: Arc<Client>,
        cache: &mut StmtCache<Statement>,
        sql: &str,
        may_send: &MaySend<'_>,
    ) -> impl Future<Output = Result<Response<'_, Self::Output>, Error>> + Send;
}

struct Fetch<'a, E> {
    shape: &'a Shape<'a>,
    encode: E,
}

impl<E: Encode> Request for Fetch<'_, E> {
    type Output = Fetched;

    async fn send(
        &self,
        client: Arc<Client>,
        cache: &mut StmtCache<Statement>,
        sql: &str,
        may_send: &MaySend<'_>,
    ) -> Result<Response<'_, Fetched>, Error> {
        exec::send_fetch(client, cache, sql, self.shape, &self.encode, may_send).await
    }
}

struct Execute<E>(E);

impl<E: Encode> Request for Execute<E> {
    type Output = u64;

    async fn send(
        &self,
        client: Arc<Client>,
        cache: &mut StmtCache<Statement>,
        sql: &str,
        may_send: &MaySend<'_>,
    ) -> Result<Response<'_, u64>, Error> {
        exec::send_execute(client, cache, sql, &self.0, may_send).await
    }
}

/// What one submitted statement runs with.
#[derive(Debug)]
pub struct Session {
    cancel: Cancel,
    entry: Arc<Entry>,
    previous: Option<Turn>,
    // held until the statement is on the wire, or until it is over when it changes the session
    turn: Option<oneshot::Sender<()>>,
}

// refuses a statement that nobody waits for any more, or whose pipeline or connection is gone
fn may_send(cancel: &Cancel, entry: &Entry) -> Result<(), Error> {
    if cancel.state.is_closed() {
        return Err(CoreError::Closed.into());
    }
    if entry.abandoned.load(Ordering::Acquire) || entry.scope.borrow().stage == Stage::Torn {
        return Err(Error::Interface(
            "the pipeline was shut down before the statement was sent".to_owned(),
        ));
    }
    Ok(())
}

impl Session {
    // waits for the turn to send, and refuses what must not be sent
    async fn enter(&mut self, sql: &str) -> Result<(), Error> {
        if let Some(previous) = self.previous.take() {
            // nothing is ever sent on it: it resolves when the sender is dropped
            let _ = previous.await;
        }
        may_send(&self.cancel, &self.entry)?;
        // the server would read the statements behind a COPY as its data, and every later response
        // would reach the wrong caller
        if is_copy(sql) {
            return Err(Error::Interface("COPY cannot run in a pipeline".to_owned()));
        }
        if opens_transaction(sql) {
            self.cancel.state.mark_maybe_in_txn();
        }
        Ok(())
    }

    // sends the request, then reads the response; a stale plan is retried once, which runs the
    // statement behind the ones already sent
    async fn run<R: Request>(mut self, sql: &str, request: R) -> Result<R::Output, Error> {
        self.enter(sql).await?;
        let barrier = changes_session(sql);
        let mut retrier = Retrier::default();
        loop {
            let mut conn = self.cancel.backend.conn.lock().await;
            let parts = conn.shared_parts()?;
            let taint = parts.taint;
            // asked again after the prepare, during which the caller may have gone
            let still = || may_send(&self.cancel, &self.entry);
            let response = request.send(parts.client, parts.cache, sql, &still).await;
            // the connection is free while the server answers, for the next statement to send
            drop(conn);
            if !barrier {
                self.turn = None;
            }
            let result = match response {
                Ok(response) => response.await,
                Err(err) => Err(err),
            };
            // as `Connection::settled`: a drift is reported before rows that may be mis-decoded
            let result = result.and_then(|value| {
                taint
                    .drift()
                    .map_or(Ok(value), |drift| Err(Error::Drift(drift)))
            });
            match result {
                Ok(value) => return Ok(value),
                Err(err) => {
                    // a connection closed under the statement cancels it, which is not its failure
                    if self.cancel.state.is_closed() {
                        return Err(CoreError::Closed.into());
                    }
                    let mut conn = self.cancel.backend.conn.lock().await;
                    let Ok(parts) = conn.shared_parts() else {
                        return Err(err);
                    };
                    let outcome = retrier.on_error(err, parts.cache, sql);
                    drop(conn);
                    outcome?;
                }
            }
        }
    }

    /// `exec::fetch` on the pipeline.
    ///
    /// # Errors
    /// As `exec::fetch`, plus `Interface` for a statement that cannot or may no longer be sent.
    pub async fn fetch(
        self,
        sql: &str,
        shape: &Shape<'_>,
        encode: impl Encode + Send,
    ) -> Result<Fetched, Error> {
        self.run(sql, Fetch { shape, encode }).await
    }

    /// `exec::execute` on the pipeline.
    ///
    /// # Errors
    /// As `exec::execute`, plus `Interface` for a statement that cannot or may no longer be sent.
    pub async fn execute(self, sql: &str, encode: impl Encode + Send) -> Result<u64, Error> {
        self.run(sql, Execute(encode)).await
    }
}

#[derive(Debug)]
pub struct Pipeline {
    cancel: Cancel,
    scope: Arc<watch::Sender<Scope>>,
    // the turn of the statement submitted last
    tail: Mutex<Option<Turn>>,
}

impl Pipeline {
    /// Takes over the connection's claim, which is released once the pipeline has ended and every
    /// statement in it is over.
    #[must_use]
    pub fn open(cancel: Cancel, claim: Claim) -> Self {
        let scope = Arc::new(watch::Sender::new(Scope::default()));
        cancel
            .handle
            .spawn(supervise(cancel.clone(), claim, Arc::clone(&scope)));
        Self {
            cancel,
            scope,
            tail: Mutex::new(None),
        }
    }

    #[must_use]
    pub fn teardown_handle(&self) -> Teardown {
        Teardown(Arc::clone(&self.scope))
    }

    /// Starts `work` in a task of its own. Statements are sent in the order of these calls. The
    /// pipeline is not over before `work` is, and any error of `work` counts as a failure in it.
    ///
    /// # Errors
    /// `Closed` on a closed connection, `Interface` once the pipeline has ended.
    pub fn submit<T, E, F, Fut>(&self, work: F) -> Result<Call<T, E>, Error>
    where
        T: Send + 'static,
        E: Send + 'static,
        F: FnOnce(Session) -> Fut + Send + 'static,
        Fut: Future<Output = Result<T, E>> + Send,
    {
        if self.cancel.state.is_closed() {
            return Err(CoreError::Closed.into());
        }
        // held across the count, so the order of turns is the order of submission
        let mut tail = self.tail.lock().unwrap_or_else(PoisonError::into_inner);
        let accepted = self.scope.send_if_modified(|scope| {
            if scope.stage != Stage::Open {
                return false;
            }
            scope.running += 1;
            scope.waited += 1;
            true
        });
        if !accepted {
            return Err(Error::Interface("the pipeline has ended".to_owned()));
        }
        let entry = Arc::new(Entry {
            scope: Arc::clone(&self.scope),
            abandoned: AtomicBool::new(false),
            left: AtomicBool::new(false),
        });
        let (turn, next) = oneshot::channel();
        let session = Session {
            cancel: self.cancel.clone(),
            entry: Arc::clone(&entry),
            previous: tail.replace(next),
            turn: Some(turn),
        };
        drop(tail);
        let (tx, result) = oneshot::channel();
        let mut running = Running {
            entry: Arc::clone(&entry),
            failed: true,
        };
        self.cancel.handle.spawn(async move {
            let out = work(session).await;
            running.failed = out.is_err();
            // counted out before the caller resumes, so it sees the pipeline as it is now
            drop(running);
            let _ = tx.send(out);
        });
        Ok(Call {
            result,
            abandon: Abandon(entry),
        })
    }

    /// Stops accepting statements.
    pub fn end(&self) {
        self.scope
            .send_modify(|scope| scope.stage = scope.stage.max(Stage::Ended));
    }

    /// Ends the pipeline now and returns a future that resolves once the connection is free again,
    /// with whether any statement failed or was abandoned. Dropping the future changes nothing.
    pub fn finish(&self) -> impl Future<Output = bool> + Send + use<> {
        self.end();
        let mut scope = self.scope.subscribe();
        let sender = Arc::clone(&self.scope);
        async move {
            // the sender is held here, so the wait cannot fail
            let failed = scope
                .wait_for(|scope| scope.released)
                .await
                .map_or(true, |scope| scope.failed);
            drop(sender);
            failed
        }
    }
}

impl Drop for Pipeline {
    fn drop(&mut self) {
        self.end();
    }
}

// releases the claim, and until then cancels what runs when nobody waits for it any more
async fn supervise(cancel: Cancel, claim: Claim, sender: Arc<watch::Sender<Scope>>) {
    let mut changes = sender.subscribe();
    loop {
        let scope = *changes.borrow_and_update();
        let closed = cancel.state.is_closed();
        if closed && scope.stage != Stage::Torn {
            Teardown(Arc::clone(&sender)).run();
            continue;
        }
        let ended = scope.stage != Stage::Open;
        if ended && scope.running == 0 {
            break;
        }
        // no new statement can arrive once ended, so a request can only reach abandoned ones
        if scope.running > 0 && (scope.stage == Stage::Torn || (ended && scope.waited == 0)) {
            cancel.state.mark_maybe_in_txn();
            // a request that was not acknowledged can still arrive, and would cancel whatever runs then, so the
            // connection must not return to service. The next round tries again, to stop what still runs
            if cancel.backend.send_cancel().await.is_err() {
                cancel.state.mark_broken();
            }
            let _ = tokio::time::timeout(RECANCEL_EVERY, changes.changed()).await;
        } else {
            tokio::select! {
                _ = changes.changed() => {}
                () = cancel.state.wait_closed(), if !closed => {}
            }
        }
    }
    drop(claim);
    sender.send_modify(|scope| scope.released = true);
}

#[cfg(test)]
mod tests {
    use crate::conn::{changes_session, is_copy};

    #[test]
    fn detects_copy() {
        for sql in [
            "COPY t FROM STDIN",
            " -- a\n copy (SELECT 1) TO STDOUT",
            "/**/;Copy t TO STDOUT",
        ] {
            assert!(is_copy(sql), "{sql}");
        }
        for sql in ["SELECT 'COPY'", "copyright()", "-- COPY\nSELECT 1", ""] {
            assert!(!is_copy(sql), "{sql}");
        }
    }

    #[test]
    fn detects_statements_that_change_the_session() {
        for sql in [
            "SET client_encoding = 'LATIN1'",
            "-- a\nset local statement_timeout = 1",
            "RESET ALL",
            "DISCARD ALL",
            "DEALLOCATE ALL",
            "SELECT pg_catalog.SET_CONFIG('a.b', 'c', false)",
        ] {
            assert!(changes_session(sql), "{sql}");
        }
        for sql in ["SELECT 1", "UPDATE t SET a = 1", "settle()", ""] {
            assert!(!changes_session(sql), "{sql}");
        }
    }
}
