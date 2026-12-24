use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Duration;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use pyo3_async_runtimes::tokio::future_into_py;
use rowx_core::error::CoreError;
use rowx_core::state::State;
use rowx_postgres::cancel::{Cancel, PgBackend};
use rowx_postgres::conn::{
    Connection as PgConnection, begin_sql, release_savepoint_sql, rollback_to_savepoint_sql,
    savepoint_sql,
};
use rowx_postgres::dsn::ConnectOptions;
use rowx_postgres::error::Error;
use rowx_postgres::pipeline::{Pipeline as PgPipeline, Teardown};
use rowx_postgres::pool::{Pool as PgPool, Pooled};
use rowx_py_core::row::ColumnFlag;
use tokio::runtime::Handle;
use tokio::sync::Mutex;

use crate::errors::{PgError, interface_error, to_py_err};
use crate::exec::{self, Access, Depth, FetchArgs};
use crate::named::RowShape;
use crate::pipeline::Pipeline;
use crate::stream::{RowStream, StreamArgs};
use rowx_py_core::exec::settle;
use rowx_py_core::runtime;

#[pyclass(frozen, module = "rowx_postgres._core", name = "Connection")]
#[derive(Debug)]
pub struct Connection {
    pub(crate) cancel: Cancel,
    pub(crate) access: Access,
    // the checkout of a pooled connection, until it is released or detached
    pooled: StdMutex<Option<Pooled>>,
    reset_done: Option<Arc<AtomicBool>>,
    // the last pipeline opened here, which a release or a settle has to shut down
    pipeline: StdMutex<Option<Teardown>>,
    init_pending: AtomicBool,
    #[pyo3(get)]
    statement_cache_size: usize,
}

impl Connection {
    #[must_use]
    pub fn new(conn: PgConnection, handle: Handle, statement_cache_size: usize) -> Self {
        Self {
            cancel: Cancel {
                state: Arc::new(State::default()),
                backend: PgBackend {
                    target: conn.cancel_target(),
                    conn: Arc::new(Mutex::new(conn)),
                },
                handle,
            },
            access: Access::default(),
            pooled: StdMutex::new(None),
            reset_done: None,
            pipeline: StdMutex::new(None),
            init_pending: AtomicBool::new(false),
            statement_cache_size,
        }
    }

    /// Wraps a checkout: its lease is what every claim on this connection is checked against.
    ///
    /// # Errors
    /// `Closed` when the checkout was already released.
    pub fn pooled(
        pooled: Pooled,
        pool: PgPool,
        statement_cache_size: usize,
    ) -> Result<Self, CoreError> {
        let conn = pooled.conn()?;
        let cancel = conn.cancel.clone();
        let reset_done = Arc::clone(&conn.reset_done);
        let access = Access {
            lease: Some(pooled.lease()),
            pool: Some(pool),
        };
        let init_pending = pooled.init_pending();
        Ok(Self {
            cancel,
            access,
            pooled: StdMutex::new(Some(pooled)),
            reset_done: Some(reset_done),
            pipeline: StdMutex::new(None),
            init_pending: AtomicBool::new(init_pending),
            statement_cache_size,
        })
    }

    fn slot(&self) -> std::sync::MutexGuard<'_, Option<Pooled>> {
        self.pooled
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    /// Takes the checkout and revokes the lease at once, so a stream built on it cannot claim the
    /// connection again before the release has run.
    ///
    /// # Errors
    /// `Closed` when it was already released or detached.
    pub fn take_pooled(&self, reset_done: bool) -> Result<Pooled, CoreError> {
        let pooled = self.slot().take().ok_or(CoreError::Closed)?;
        if reset_done && let Some(flag) = &self.reset_done {
            flag.store(true, Ordering::Release);
        }
        self.cancel.state.renew_lease();
        self.teardown_pipeline();
        Ok(pooled)
    }

    // an open pipeline holds the claim until it ends, which the release would wait for in vain
    fn teardown_pipeline(&self) {
        let pipeline = self
            .pipeline
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take();
        if let Some(pipeline) = pipeline {
            pipeline.run();
        }
    }
}

#[pymethods]
impl Connection {
    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        // closing a pooled connection gives it back
        if let Ok(pooled) = self.take_pooled(false) {
            return future_into_py(py, async move {
                pooled.release().await;
                Ok(())
            });
        }
        let cancel = self.cancel.clone();
        future_into_py(py, async move {
            let running = cancel.state.is_busy();
            cancel.state.close();
            if running {
                // an operation that is still running would hold the lock for its full length;
                // a failed request is fine because dropping the client ends the query anyway
                let _ = cancel.backend.target.request().await;
            }
            cancel.backend.conn.lock().await.close().await;
            Ok(())
        })
    }

    // the argument list is fixed by Executor._fetch in packages/rowx-core/src/rowx_core/_executor.py
    #[allow(clippy::too_many_arguments)]
    #[pyo3(name = "_fetch")]
    fn fetch<'py>(
        &self,
        py: Python<'py>,
        sql: String,
        params: &Bound<'py, PyList>,
        mask: Option<Vec<ColumnFlag>>,
        scalar: bool,
        limit_one: bool,
        arity: Option<usize>,
        shape: Option<Py<RowShape>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let args = FetchArgs {
            sql,
            mask,
            scalar,
            limit_one,
            arity,
            shape,
        };
        exec::fetch(py, &self.cancel, &self.access, params, args)
    }

    // the argument list is fixed by Executor._stream in packages/rowx-core/src/rowx_core/_executor.py
    #[allow(clippy::too_many_arguments)]
    #[pyo3(name = "_stream")]
    fn stream(
        &self,
        py: Python<'_>,
        sql: String,
        params: &Bound<'_, PyList>,
        mask: Option<Vec<ColumnFlag>>,
        scalar: bool,
        arity: Option<usize>,
        batch_size: usize,
        shape: Option<Py<RowShape>>,
    ) -> PyResult<RowStream> {
        let args = StreamArgs {
            sql,
            mask,
            scalar,
            arity,
            batch_size,
            shape,
        };
        RowStream::new(py, &self.cancel, &self.access, params, args)
    }

    #[pyo3(name = "_execute")]
    fn execute<'py>(
        &self,
        py: Python<'py>,
        sql: String,
        params: &Bound<'py, PyList>,
    ) -> PyResult<Bound<'py, PyAny>> {
        exec::execute(py, &self.cancel, &self.access, params, sql)
    }

    #[pyo3(name = "_execute_script")]
    fn execute_script<'py>(&self, py: Python<'py>, sql: String) -> PyResult<Bound<'py, PyAny>> {
        exec::execute_script(py, &self.cancel, &self.access, sql)
    }

    fn ping<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        exec::simple(py, &self.cancel, &self.access, Some(String::new()), false)
    }

    fn reset<'py>(&self, py: Python<'py>, query: Option<String>) -> PyResult<Bound<'py, PyAny>> {
        exec::simple(py, &self.cancel, &self.access, query, true)
    }

    #[pyo3(name = "_begin")]
    fn begin<'py>(
        &self,
        py: Python<'py>,
        isolation: Option<&str>,
        readonly: bool,
        deferrable: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        if self.cancel.state.txn_depth() > 0 {
            return Err(interface_error(
                py,
                "the connection is already in a transaction; use Transaction.transaction() for a savepoint",
            ));
        }
        let sql = begin_sql(isolation, readonly, deferrable).map_err(|e| to_py_err(py, &e))?;
        exec::txn_step(
            py,
            &self.cancel,
            &self.access,
            sql,
            Depth::Enter("ROLLBACK".to_owned()),
        )
    }

    // resolves to the depth, which names the savepoint
    #[pyo3(name = "_savepoint")]
    fn savepoint<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let depth = self.cancel.state.txn_depth();
        if depth == 0 {
            return Err(interface_error(py, "there is no open transaction"));
        }
        let n = depth + 1;
        exec::txn_step(
            py,
            &self.cancel,
            &self.access,
            savepoint_sql(n),
            // a cancel request that aborts one try leaves the transaction aborted, which the rollback to the
            // (still empty) savepoint clears, so the undo can simply be tried again
            Depth::Enter(format!(
                "{}; {}",
                rollback_to_savepoint_sql(n),
                release_savepoint_sql(n)
            )),
        )
    }

    #[pyo3(name = "_release_savepoint")]
    fn release_savepoint<'py>(&self, py: Python<'py>, n: u32) -> PyResult<Bound<'py, PyAny>> {
        exec::txn_step(
            py,
            &self.cancel,
            &self.access,
            release_savepoint_sql(n),
            Depth::Leave,
        )
    }

    #[pyo3(name = "_rollback_to_savepoint")]
    fn rollback_to_savepoint<'py>(&self, py: Python<'py>, n: u32) -> PyResult<Bound<'py, PyAny>> {
        exec::txn_step(
            py,
            &self.cancel,
            &self.access,
            rollback_to_savepoint_sql(n),
            Depth::Keep,
        )
    }

    #[pyo3(name = "_end_transaction")]
    fn end_transaction<'py>(&self, py: Python<'py>, commit: bool) -> PyResult<Bound<'py, PyAny>> {
        exec::end_transaction(py, &self.cancel, &self.access, commit)
    }

    /// Claims the connection for a pipeline; `None` while a cancelled operation is still settling.
    #[pyo3(name = "_pipeline")]
    fn pipeline(&self, py: Python<'_>) -> PyResult<Option<Pipeline>> {
        let claim = self
            .access
            .claim(&self.cancel.state)
            .map_err(|e| to_py_err(py, &e.into()))?;
        Ok(claim.map(|claim| {
            let pipeline = PgPipeline::open(self.cancel.clone(), claim);
            *self
                .pipeline
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) =
                Some(pipeline.teardown_handle());
            Pipeline::new(pipeline, self.cancel.clone(), self.access.clone())
        }))
    }

    #[pyo3(name = "_wait_settled")]
    fn wait_settled<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let state = Arc::clone(&self.cancel.state);
        future_into_py(py, async move {
            state.wait_settled().await.map_err(PgError::from)?;
            Ok(())
        })
    }

    #[getter]
    fn closed(&self) -> bool {
        self.cancel.state.is_closed()
    }

    // the open transaction and savepoints the session holds; a caller cancelled while entering one
    // compares it with the depth before, to learn whether it opened after all
    #[getter(_txn_depth)]
    fn txn_depth(&self) -> u32 {
        self.cancel.state.txn_depth()
    }

    /// Cancels and settles whatever still runs on the connection, so a reset hook can use it.
    #[pyo3(name = "_settle")]
    fn settle<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.teardown_pipeline();
        let cancel = self.cancel.clone();
        future_into_py(py, async move {
            settle(&cancel.state, &cancel.backend)
                .await
                .map_err(PgError::from)?;
            Ok(())
        })
    }

    #[getter]
    fn init_pending(&self) -> bool {
        self.init_pending.load(Ordering::Acquire)
    }

    #[pyo3(name = "_clear_init_pending")]
    fn clear_init_pending(&self) {
        self.init_pending.store(false, Ordering::Release);
        if let Some(pooled) = self.slot().as_mut() {
            pooled.clear_init_pending();
        }
    }

    /// Takes the connection out of the pool for good; it then behaves like one from `connect`.
    fn detach(&self, py: Python<'_>) -> PyResult<()> {
        let taken = self.slot().take();
        taken
            .ok_or_else(|| interface_error(py, "the connection is not checked out of a pool"))?
            .detach()
            .map_err(|e| to_py_err(py, &e.into()))?;
        Ok(())
    }
}

fn pairs(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<Vec<(String, String)>> {
    let items = obj.getattr(name)?.call_method0("items")?;
    items.try_iter()?.map(|item| item?.extract()).collect()
}

// reads a `rowx_postgres.ConnectOptions`; the shared Python never imports this module
pub(crate) fn options_from_py(py: Python<'_>, opts: &Bound<'_, PyAny>) -> PyResult<ConnectOptions> {
    let timeout: Option<f64> = opts.getattr("connect_timeout")?.extract()?;
    let connect_timeout = timeout
        .map(|secs| {
            Duration::try_from_secs_f64(secs).map_err(|_| {
                interface_error(
                    py,
                    "connect_timeout must be a non-negative number of seconds",
                )
            })
        })
        .transpose()?;
    Ok(ConnectOptions {
        host: opts.getattr("host")?.extract()?,
        port: opts.getattr("port")?.extract()?,
        user: opts.getattr("user")?.extract()?,
        password: opts.getattr("password")?.extract()?,
        database: opts.getattr("database")?.extract()?,
        sslmode: opts.getattr("sslmode")?.extract()?,
        sslrootcert: opts.getattr("sslrootcert")?.extract()?,
        sslcert: opts.getattr("sslcert")?.extract()?,
        sslkey: opts.getattr("sslkey")?.extract()?,
        channel_binding: opts.getattr("channel_binding")?.extract()?,
        connect_timeout,
        statement_cache_size: opts.getattr("statement_cache_size")?.extract()?,
        application_name: opts.getattr("application_name")?.extract()?,
        server_settings: pairs(opts, "server_settings")?,
        extra: pairs(opts, "extra")?,
    })
}

/// # Errors
/// `InterfaceError` for a DSN that cannot be parsed or uses an unsupported setting.
#[pyfunction]
pub fn parse_dsn<'py>(py: Python<'py>, dsn: &str) -> PyResult<Bound<'py, PyDict>> {
    let opts = ConnectOptions::from_dsn(dsn).map_err(|e| to_py_err(py, &e))?;
    options_to_dict(py, opts)
}

/// `ConnectOptions.from_libpq_env`: the DSN and overrides first, then the variables of `environ` and
/// the password file for what they left unset. Returns the fields and a warning to raise.
///
/// A `None` in `environ` is a value that is not UTF-8, which is an error only if it is used.
///
/// # Errors
/// `InterfaceError` for bad options, and for a variable rowx cannot honour.
#[pyfunction]
pub fn apply_libpq_env<'py>(
    py: Python<'py>,
    options: &Bound<'py, PyAny>,
    environ: &Bound<'py, PyDict>,
) -> PyResult<(Bound<'py, PyDict>, Option<&'static str>)> {
    let options = options_from_py(py, options)?;
    let environ: HashMap<String, Option<String>> = environ.extract()?;
    let read = |name: &str| match environ.get(name) {
        Some(None) => Err(Error::Interface(format!(
            "environment variable {name} is not valid UTF-8"
        ))),
        found => Ok(found.cloned().flatten()),
    };
    // the password file is read without the GIL
    let resolved = py
        .detach(|| options.with_libpq_env(&read))
        .map_err(|e| to_py_err(py, &e))?;
    Ok((options_to_dict(py, resolved.options)?, resolved.warning))
}

/// # Errors
/// `InterfaceError` for a DSN that cannot be parsed or uses an unsupported setting.
#[pyfunction]
pub fn parse_dsn_as_written<'py>(py: Python<'py>, dsn: &str) -> PyResult<Bound<'py, PyDict>> {
    let opts = ConnectOptions::from_dsn_as_written(dsn).map_err(|e| to_py_err(py, &e))?;
    options_to_dict(py, opts)
}

fn options_to_dict(py: Python<'_>, opts: ConnectOptions) -> PyResult<Bound<'_, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("host", opts.host)?;
    out.set_item("port", opts.port)?;
    out.set_item("user", opts.user)?;
    out.set_item("password", opts.password)?;
    out.set_item("database", opts.database)?;
    out.set_item("sslmode", opts.sslmode)?;
    out.set_item("sslrootcert", opts.sslrootcert)?;
    out.set_item("sslcert", opts.sslcert)?;
    out.set_item("sslkey", opts.sslkey)?;
    out.set_item("channel_binding", opts.channel_binding)?;
    out.set_item(
        "connect_timeout",
        opts.connect_timeout.map(|t| t.as_secs_f64()),
    )?;
    out.set_item("application_name", opts.application_name)?;
    out.set_item(
        "server_settings",
        opts.server_settings.into_iter().collect::<HashMap<_, _>>(),
    )?;
    out.set_item("extra", opts.extra.into_iter().collect::<HashMap<_, _>>())?;
    Ok(out)
}

/// # Errors
/// `InterfaceError` for a bad `connect_timeout`; connection failures surface when the future is awaited.
#[pyfunction]
pub fn connect<'py>(py: Python<'py>, options: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let options = options_from_py(py, options)?;
    let handle = runtime::handle()?;
    future_into_py(py, async move {
        let connecting = PgConnection::connect(&options, &handle);
        let limit = options.connect_timeout.filter(|t| !t.is_zero());
        let result = match limit {
            Some(limit) => tokio::time::timeout(limit, connecting)
                .await
                .unwrap_or_else(|_| Err(Error::Interface("connection timed out".to_owned()))),
            None => connecting.await,
        };
        let conn = result.map_err(PgError)?;
        Ok(Connection::new(conn, handle, options.statement_cache_size))
    })
}
