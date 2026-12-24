use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::{PyCFunction, PyList};
use pyo3_async_runtimes::tokio::future_into_py;
use rowx_core::error::CoreError;
use rowx_core::row_shape::Mapping;
use rowx_core::state::State;
use rowx_postgres::cancel::{self, Cancel, Hook};
use rowx_postgres::conn::{may_open_transaction, opens_transaction};
use rowx_postgres::error::Error;
use rowx_postgres::exec::{self, Raw, ScriptRun, Shape};
use rowx_postgres::pool::{PgManager, is_stale_plan, reset_batches};
use rowx_postgres::{Row, Type};
use rowx_py_core::exec::watch;
use rowx_py_core::row::{self, BACKEND, ColumnFlag, Layout, nullable_mask};

use crate::codec::{self, Choice, PyParam};
use crate::errors::{PgError, interface_error, named_to_py_err, to_py_err};
use crate::named::{RowShape, layout_named};

/// How a call reaches its connection; a stale-plan error bumps the pool's schema epoch.
pub type Access = rowx_py_core::exec::Access<PgManager>;

#[derive(Debug)]
pub struct FetchArgs {
    pub sql: String,
    // one per column: bit 0 is nullable, bit 1 reads an `interval` as `rowx_postgres.Interval`, and a `StrEnum`
    // column carries its members
    pub mask: Option<Vec<ColumnFlag>>,
    pub scalar: bool,
    pub limit_one: bool,
    pub arity: Option<usize>,
    // a named row type; `mask`, `scalar` and `arity` are then unused
    pub shape: Option<Py<RowShape>>,
}

// bit 1 of the per-column flags: an `interval` is read as `rowx_postgres.Interval`
const SPAN: u8 = BACKEND;

// tries of the statement that undoes a transaction or savepoint whose caller was cancelled: a cancel request
// resent while the task still runs can abort one of them
const UNDO_ATTEMPTS: usize = 3;

/// What only the PostgreSQL binding does with an [`Access`].
pub trait AccessExt {
    /// `fail`, and a stale cached plan also bumps the pool's schema epoch.
    fn fail(&self, state: &State, err: Error) -> PgError;
}

impl AccessExt for Access {
    fn fail(&self, state: &State, err: Error) -> PgError {
        if is_stale_plan(&err)
            && let Some(pool) = &self.pool
        {
            pool.bump_epoch();
        }
        fail(state, err)
    }
}

/// # Errors
/// `ConnectionBusyError`/`InterfaceError` when the connection cannot be claimed or a parameter cannot be extracted.
pub fn fetch<'py>(
    py: Python<'py>,
    cancel: &Cancel,
    access: &Access,
    params: &Bound<'py, PyList>,
    args: FetchArgs,
) -> PyResult<Bound<'py, PyAny>> {
    let params = codec::extract(py, params)?;
    // claimed synchronously so a second call made before the first is awaited fails immediately
    let claim = access
        .claim(&cancel.state)
        .map_err(|e| to_py_err(py, &e.into()))?;
    let cancel = cancel.clone();
    let access = access.clone();
    let hook = Hook::new(claim);
    let watched = hook.clone();
    let future = future_into_py(py, async move {
        run_fetch(cancel, access, hook, params, args).await
    })?;
    watch(&future, watched)?;
    Ok(future)
}

/// The asynchronous half of `fetch`, also used by a pool after acquiring a connection.
///
/// # Errors
/// Any error the query raises, mapped to its Python exception.
pub async fn run_fetch(
    cancel: Cancel,
    access: Access,
    hook: Hook,
    params: Vec<PyParam>,
    args: FetchArgs,
) -> PyResult<Py<PyAny>> {
    access
        .reserve(&cancel.state, &hook)
        .await
        .map_err(PgError::from)?;
    let inner = Arc::clone(&cancel.backend.conn);
    let layout = Layout::new(args.scalar, args.mask.as_deref());
    let nullable = args.mask.as_deref().map(nullable_mask);
    let named = args
        .shape
        .as_ref()
        .map(|shape| Python::attach(|py| shape.clone_ref(py)));
    let io_shape = named
        .as_ref()
        .map(|shape| Python::attach(|py| shape.clone_ref(py)));
    // the operation owns the request; dropping this future while it runs cancels it
    let state = Arc::clone(&cancel.state);
    let pending = cancel::spawn(&cancel, &hook, async move {
        note_sql(&state, &args.sql);
        let mut conn = inner.lock().await;
        let shape = driver_shape(
            io_shape.as_ref().map(Py::get),
            nullable.as_deref(),
            args.scalar,
            args.limit_one,
            args.arity,
        );
        let result = match conn.parts() {
            Ok((client, cache)) => {
                exec::fetch(client, cache, &args.sql, &shape, |types: &[Type]| {
                    codec::encode_all(&params, types)
                })
                .await
            }
            Err(e) => Err(e),
        };
        // the response is consumed, so a drift it caused is seen; its rows may be mis-decoded
        conn.settled(result)
    })
    .map_err(|e| PgError(e.into()))?;
    let (rows, mapping) = pending
        .wait()
        .await
        .map_err(|e| PgError(e.into()))?
        .map_err(|e| fail_named(&access, &cancel.state, e, named.as_ref()))?;
    fetched(&rows, mapping.as_ref(), named.as_ref(), layout)
}

/// The Python rows of a finished fetch.
///
/// # Errors
/// `DecodeError` for a value that cannot be decoded, `RowConstructError` for a named row whose
/// constructor raised.
pub fn fetched(
    rows: &[Row],
    mapping: Option<&Mapping>,
    named: Option<&Py<RowShape>>,
    layout: Layout,
) -> PyResult<Py<PyAny>> {
    Python::attach(|py| {
        let layout = match (named, rows.first()) {
            (Some(shape), Some(first)) => {
                // a mapping is always published with a named shape; running on without one would
                // silently decode tuples
                let Some(mapping) = mapping else {
                    return Err(interface_error(
                        py,
                        "a named row type was given no column mapping",
                    ));
                };
                layout_named(py, shape.get(), mapping, first)?
            }
            _ => layout,
        };
        build(py, rows, &layout)
    })
}

/// The driver's view of what the caller expects: the named shape when there is one (its nullability
/// is per field), otherwise the tuple or scalar arguments.
#[must_use]
pub fn driver_shape<'a>(
    named: Option<&'a RowShape>,
    nullable: Option<&'a [bool]>,
    scalar: bool,
    limit_one: bool,
    arity: Option<usize>,
) -> Shape<'a> {
    named.map_or_else(
        || Shape {
            mask: nullable,
            scalar,
            limit_one,
            arity,
            ..Shape::default()
        },
        |named| named.data().shape(limit_one),
    )
}

/// `fail`, and a named row's mapping or NULL error is rendered with the row type's name and keys.
pub fn fail_named(
    access: &Access,
    state: &State,
    err: Error,
    shape: Option<&Py<RowShape>>,
) -> PyErr {
    let err = access.fail(state, err);
    Python::attach(|py| match shape {
        Some(shape) => named_to_py_err(py, &err.0, shape.get()),
        None => err.into(),
    })
}

/// # Errors
/// `ConnectionBusyError`/`InterfaceError` when the connection cannot be claimed or a parameter cannot be extracted.
pub fn execute<'py>(
    py: Python<'py>,
    cancel: &Cancel,
    access: &Access,
    params: &Bound<'py, PyList>,
    sql: String,
) -> PyResult<Bound<'py, PyAny>> {
    let params = codec::extract(py, params)?;
    let claim = access
        .claim(&cancel.state)
        .map_err(|e| to_py_err(py, &e.into()))?;
    let cancel = cancel.clone();
    let access = access.clone();
    let hook = Hook::new(claim);
    let watched = hook.clone();
    let future = future_into_py(py, async move {
        run_execute(cancel, access, hook, params, sql).await
    })?;
    watch(&future, watched)?;
    Ok(future)
}

/// The asynchronous half of `execute`.
///
/// # Errors
/// Any error the statement raises, mapped to its Python exception.
pub async fn run_execute(
    cancel: Cancel,
    access: Access,
    hook: Hook,
    params: Vec<PyParam>,
    sql: String,
) -> PyResult<u64> {
    access
        .reserve(&cancel.state, &hook)
        .await
        .map_err(PgError::from)?;
    let inner = Arc::clone(&cancel.backend.conn);
    let state = Arc::clone(&cancel.state);
    let pending = cancel::spawn(&cancel, &hook, async move {
        note_sql(&state, &sql);
        let mut conn = inner.lock().await;
        let result = match conn.parts() {
            Ok((client, cache)) => {
                exec::execute(client, cache, &sql, |types: &[Type]| {
                    codec::encode_all(&params, types)
                })
                .await
            }
            Err(e) => Err(e),
        };
        conn.settled(result)
    })
    .map_err(|e| PgError(e.into()))?;
    let count = pending
        .wait()
        .await
        .map_err(|e| PgError(e.into()))?
        .map_err(|e| access.fail(&cancel.state, e))?;
    Ok(count)
}

/// # Errors
/// `ConnectionBusyError`/`InterfaceError` when the connection cannot be claimed.
pub fn execute_script<'py>(
    py: Python<'py>,
    cancel: &Cancel,
    access: &Access,
    sql: String,
) -> PyResult<Bound<'py, PyAny>> {
    let claim = access
        .claim(&cancel.state)
        .map_err(|e| to_py_err(py, &e.into()))?;
    let cancel = cancel.clone();
    let access = access.clone();
    let hook = Hook::new(claim);
    let watched = hook.clone();
    let future = future_into_py(py, async move {
        run_execute_script(cancel, access, hook, sql).await
    })?;
    watch(&future, watched)?;
    Ok(future)
}

/// The asynchronous half of `execute_script`.
///
/// # Errors
/// Any error a statement raises, mapped to its Python exception.
pub async fn run_execute_script(
    cancel: Cancel,
    access: Access,
    hook: Hook,
    sql: String,
) -> PyResult<Vec<u64>> {
    access
        .reserve(&cancel.state, &hook)
        .await
        .map_err(PgError::from)?;
    let inner = Arc::clone(&cancel.backend.conn);
    let state = Arc::clone(&cancel.state);
    let pending = cancel::spawn(&cancel, &hook, async move {
        if may_open_transaction(&sql) {
            state.mark_maybe_in_txn();
        }
        let mut conn = inner.lock().await;
        let run = match conn.client() {
            Ok(client) => exec::execute_script(client, &sql).await,
            Err(e) => ScriptRun {
                result: Err(e),
                desynced: false,
            },
        };
        if run.desynced {
            conn.abandon();
            state.mark_broken();
            return run.result;
        }
        conn.settled(run.result)
    })
    .map_err(|e| PgError(e.into()))?;
    let counts = pending
        .wait()
        .await
        .map_err(|e| PgError(e.into()))?
        .map_err(|e| access.fail(&cancel.state, e))?;
    Ok(counts)
}

/// Runs `sql` as a simple query (`ping`, `reset`). With `reset`, a `ROLLBACK` goes first when the
/// session may be inside a transaction, and the flag clears once the whole batch has succeeded.
///
/// # Errors
/// `ConnectionBusyError`/`InterfaceError` when the connection cannot be claimed.
pub fn simple<'py>(
    py: Python<'py>,
    cancel: &Cancel,
    access: &Access,
    sql: Option<String>,
    reset: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let claim = access
        .claim(&cancel.state)
        .map_err(|e| to_py_err(py, &e.into()))?;
    let cancel = cancel.clone();
    let access = access.clone();
    let hook = Hook::new(claim);
    let watched = hook.clone();
    let future = future_into_py(py, async move {
        access
            .reserve(&cancel.state, &hook)
            .await
            .map_err(PgError::from)?;
        let inner = Arc::clone(&cancel.backend.conn);
        let state = Arc::clone(&cancel.state);
        let pending = cancel::spawn(&cancel, &hook, async move {
            let conn = inner.lock().await;
            // an unconditional ROLLBACK would log a server WARNING on every idle reset
            let batches = if reset {
                reset_batches(sql.as_deref(), state.maybe_in_txn())
            } else {
                vec![sql.unwrap_or_default()]
            };
            let mut result = Ok(());
            for batch in &batches {
                result = conn.simple(batch).await;
                if result.is_err() {
                    break;
                }
            }
            drop(conn);
            result?;
            if reset {
                state.clear_maybe_in_txn();
            }
            Ok::<(), Error>(())
        })
        .map_err(|e| PgError(e.into()))?;
        pending
            .wait()
            .await
            .map_err(|e| PgError(e.into()))?
            .map_err(|e| access.fail(&cancel.state, e))?;
        Ok(())
    })?;
    watch(&future, watched)?;
    Ok(future)
}

/// What a successful transaction statement does to the helper depth. A new transaction or savepoint
/// carries the statement that undoes it.
#[derive(Debug, Clone)]
pub enum Depth {
    Enter(String),
    Leave,
    Keep,
}

/// Runs one statement of the transaction helper over the simple protocol and then adjusts the depth,
/// which it returns.
///
/// # Errors
/// `ConnectionBusyError`/`InterfaceError` when the connection cannot be claimed, or the statement's error.
pub fn txn_step<'py>(
    py: Python<'py>,
    cancel: &Cancel,
    access: &Access,
    sql: String,
    depth: Depth,
) -> PyResult<Bound<'py, PyAny>> {
    let claim = access
        .claim(&cancel.state)
        .map_err(|e| to_py_err(py, &e.into()))?;
    let cancel = cancel.clone();
    let access = access.clone();
    let hook = Hook::new(claim);
    let watched = hook.clone();
    let future = future_into_py(py, async move {
        access
            .reserve(&cancel.state, &hook)
            .await
            .map_err(PgError::from)?;
        let inner = Arc::clone(&cancel.backend.conn);
        let state = Arc::clone(&cancel.state);
        let delivery = hook.clone();
        // the depth follows the session, so it moves inside the operation, which runs to its end even
        // when nobody awaits it any more
        let pending = cancel::spawn(&cancel, &hook, async move {
            let conn = inner.lock().await;
            let stepped = conn.simple(&sql).await;
            let undo = match (stepped, depth) {
                (Err(err), _) => {
                    drop(conn);
                    return Err(err);
                }
                (Ok(()), Depth::Enter(undo)) => undo,
                (Ok(()), Depth::Leave) => {
                    drop(conn);
                    return Ok(state.leave_txn());
                }
                (Ok(()), Depth::Keep) => {
                    drop(conn);
                    return Ok(state.txn_depth());
                }
            };
            if let Some(depth) = delivery.deliver(|| state.enter_txn()) {
                drop(conn);
                return Ok(depth);
            }
            // the caller was cancelled before it could learn of the transaction or savepoint, so
            // nobody would end it; a session that keeps it is broken
            let mut undone = false;
            for _ in 0..UNDO_ATTEMPTS {
                if conn.simple(&undo).await.is_ok() {
                    undone = true;
                    break;
                }
            }
            if !undone {
                state.mark_broken();
            }
            drop(conn);
            Err(Error::Core(CoreError::Closed))
        })
        .map_err(|e| PgError(e.into()))?;
        let depth = pending
            .wait()
            .await
            .map_err(|e| PgError(e.into()))?
            .map_err(|e| access.fail(&cancel.state, e))?;
        Ok(depth)
    })?;
    watch(&future, watched)?;
    Ok(future)
}

/// Ends the outermost transaction with `COMMIT` or `ROLLBACK`.
///
/// The statement runs in a task of its own, so dropping the caller neither stops it nor sends a cancel
/// request. A caller that goes away while a `COMMIT` is in flight cannot know the outcome, so the
/// connection is marked broken.
///
/// # Errors
/// `ConnectionBusyError`/`InterfaceError` when the connection cannot be claimed, or the statement's error.
pub fn end_transaction<'py>(
    py: Python<'py>,
    cancel: &Cancel,
    access: &Access,
    commit: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let claim = access
        .claim(&cancel.state)
        .map_err(|e| to_py_err(py, &e.into()))?;
    let cancel = cancel.clone();
    let access = access.clone();
    let task = {
        let (cancel, access) = (cancel.clone(), access.clone());
        cancel.handle.clone().spawn(async move {
            let claim = access
                .settle_claim(&cancel.state, claim)
                .await
                .map_err(Error::from)?;
            let conn = cancel.backend.conn.lock().await;
            let result = conn
                .simple(if commit { "COMMIT" } else { "ROLLBACK" })
                .await;
            drop(conn);
            // a rejected COMMIT still ends the transaction; only an IO failure leaves the outcome open
            if matches!(&result, Ok(()) | Err(Error::Db { .. })) {
                cancel.state.clear_maybe_in_txn();
            } else {
                cancel.state.mark_maybe_in_txn();
            }
            drop(claim);
            result
        })
    };
    let state = Arc::clone(&cancel.state);
    let future = future_into_py(py, async move {
        task.await
            .map_err(|e| PgError(Error::Interface(e.to_string())))?
            .map_err(|e| access.fail(&cancel.state, e))?;
        Ok(())
    })?;
    if commit {
        let callback = PyCFunction::new_closure(py, None, None, move |args, _kwargs| {
            if let Ok(done) = args.get_item(0)
                && done.call_method0("cancelled")?.is_truthy()?
            {
                state.mark_broken();
            }
            PyResult::Ok(())
        })?;
        future.call_method1("add_done_callback", (callback,))?;
    }
    Ok(future)
}

/// Sets the "maybe in a transaction" flag when `sql` opens one by hand.
pub fn note_sql(state: &State, sql: &str) {
    if opens_transaction(sql) {
        state.mark_maybe_in_txn();
    }
}

// a dead connection stays dead; every other error leaves the state to the claim's drop (Idle)
pub fn fail(state: &State, err: Error) -> PgError {
    if err == Error::Core(CoreError::Broken) {
        state.mark_broken();
    }
    // 25P02: the session is inside an aborted transaction
    if matches!(&err, Error::Db { sqlstate, .. } if &**sqlstate == "25P02") {
        state.mark_maybe_in_txn();
    }
    PgError(err)
}

fn build(py: Python<'_>, rows: &[Row], layout: &Layout) -> PyResult<Py<PyAny>> {
    let mut out = Vec::with_capacity(rows.len());
    for (index, row) in rows.iter().enumerate() {
        out.push(decode_row(py, row, layout, index)?);
    }
    Ok(PyList::new(py, out)?.into_any().unbind())
}

/// `row_index` is the row's position in the returned rows, counted across stream batches.
///
/// # Errors
/// `DecodeError` for a value that cannot be decoded, `RowConstructError` for a named row whose
/// constructor raised.
pub fn decode_row<'py>(
    py: Python<'py>,
    row: &Row,
    layout: &Layout,
    row_index: usize,
) -> PyResult<Bound<'py, PyAny>> {
    row::decode_row(
        py,
        row.len(),
        |index| cell(py, row, index, layout),
        layout,
        row_index,
    )
}

/// # Errors
/// `DecodeError` for a value that cannot be decoded.
pub fn cell<'py>(
    py: Python<'py>,
    row: &Row,
    index: usize,
    layout: &Layout,
) -> PyResult<Bound<'py, PyAny>> {
    let raw = row
        .try_get::<_, Raw>(index)
        .map_err(|e| to_py_err(py, &Error::from(e)))?;
    let Some(column) = row.columns().get(index) else {
        return Err(interface_error(
            py,
            "a row has fewer columns than its layout",
        ));
    };
    let ty = column.type_();
    let choice = layout
        .flags
        .get(index)
        .map_or_else(Choice::default, |flag| Choice {
            as_span: flag.bits & SPAN != 0,
            members: flag.members.as_deref(),
        });
    codec::decode_with(py, ty, raw.0, choice)
}
