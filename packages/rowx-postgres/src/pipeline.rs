use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::PyList;
use pyo3_async_runtimes::tokio::future_into_py;
use rowx_postgres::Type;
use rowx_postgres::cancel::Cancel;
use rowx_postgres::error::Error;
use rowx_postgres::pipeline::Pipeline as PgPipeline;
use rowx_py_core::exec::on_cancel;
use rowx_py_core::row::{ColumnFlag, Layout, nullable_mask};

use crate::codec;
use crate::errors::{CallError, PgError, to_py_err};
use crate::exec::{Access, AccessExt, FetchArgs, driver_shape, fail_named, fetched};
use crate::named::RowShape;

#[pyclass(frozen, module = "rowx_postgres._core", name = "Pipeline")]
#[derive(Debug)]
pub struct Pipeline {
    inner: PgPipeline,
    cancel: Cancel,
    access: Access,
}

impl Pipeline {
    #[must_use]
    pub const fn new(inner: PgPipeline, cancel: Cancel, access: Access) -> Self {
        Self {
            inner,
            cancel,
            access,
        }
    }
}

#[pymethods]
impl Pipeline {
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
        let params = codec::extract(py, params)?;
        let args = FetchArgs {
            sql,
            mask,
            scalar,
            limit_one,
            arity,
            shape,
        };
        let layout = Layout::new(args.scalar, args.mask.as_deref());
        let state = Arc::clone(&self.cancel.state);
        let access = self.access.clone();
        // submitted now rather than when first awaited, which fixes the order of the statements
        let call = self
            .inner
            .submit(move |session| async move {
                let nullable = args.mask.as_deref().map(nullable_mask);
                let shape = driver_shape(
                    args.shape.as_ref().map(Py::get),
                    nullable.as_deref(),
                    args.scalar,
                    args.limit_one,
                    args.arity,
                );
                let encode = |types: &[Type]| codec::encode_all(&params, types);
                let (rows, mapping) = session
                    .fetch(&args.sql, &shape, encode)
                    .await
                    .map_err(|e| fail_named(&access, &state, e, args.shape.as_ref()))?;
                // inside the submitted work, so a row that cannot be built fails the pipeline even
                // when nobody waits for it
                let built = fetched(&rows, mapping.as_ref(), args.shape.as_ref(), layout)?;
                Ok::<_, CallError>(built)
            })
            .map_err(|e| to_py_err(py, &e))?;
        // the Rust future is dropped late, so a cancelled caller is recorded when asyncio says so
        let abandon = call.abandon_handle();
        let future = future_into_py(py, async move { Ok(call.wait().await?) })?;
        on_cancel(&future, move || abandon.abandon())?;
        Ok(future)
    }

    #[pyo3(name = "_execute")]
    fn execute<'py>(
        &self,
        py: Python<'py>,
        sql: String,
        params: &Bound<'py, PyList>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let params = codec::extract(py, params)?;
        let call = self
            .inner
            .submit(move |session| async move {
                let encode = |types: &[Type]| codec::encode_all(&params, types);
                session.execute(&sql, encode).await
            })
            .map_err(|e| to_py_err(py, &e))?;
        let abandon = call.abandon_handle();
        let state = Arc::clone(&self.cancel.state);
        let access = self.access.clone();
        let future = future_into_py(py, async move {
            let count = call
                .wait()
                .await
                .map_err(|e: Error| -> PgError { access.fail(&state, e) })?;
            Ok(count)
        })?;
        on_cancel(&future, move || abandon.abandon())?;
        Ok(future)
    }

    // ends the pipeline at the call, so a cancelled wait leaves it ending
    fn finish<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let finished = self.inner.finish();
        future_into_py(py, async move { Ok(finished.await) })
    }

    fn abort(&self) {
        self.inner.teardown_handle().run();
    }
}
